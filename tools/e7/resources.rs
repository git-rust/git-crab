// Linux E7 resource sampler. Build with rustc --edition 2024 tools/e7/resources.rs.
mod resources_linux;
use std::collections::BTreeMap;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::os::unix::fs::MetadataExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::process::{Child, ChildStdout, Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering::Relaxed};
use std::thread;
use std::time::{Duration, Instant, SystemTime};
use std::{env, fs};

const LOOPBACK: &str = "127.0.0.1";
type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

fn forward(mut src: &TcpStream, mut dst: &TcpStream, counter: &AtomicU64) -> io::Result<()> {
    let mut buf = [0; 32768];
    loop {
        let n = src.read(&mut buf)?;
        if n == 0 {
            return dst.shutdown(Shutdown::Write);
        }
        dst.write_all(&buf[..n])?;
        counter.fetch_add(n as u64, Relaxed);
    }
}

fn relay(client: TcpStream, port: u16, bytes: Arc<[AtomicU64; 2]>) -> io::Result<()> {
    let server = TcpStream::connect((LOOPBACK, port))?;
    client.set_nodelay(true)?;
    server.set_nodelay(true)?;

    let copy = |src: &TcpStream, dst: &TcpStream, i: usize| {
        if forward(src, dst, &bytes[i]).is_err() {
            let _ = dst.shutdown(Shutdown::Both);
            let _ = src.shutdown(Shutdown::Both);
        }
    };
    thread::scope(|s| {
        s.spawn(|| copy(&client, &server, 0));
        copy(&server, &client, 1);
    });
    Ok(())
}

fn proxy(forge: bool) -> Result<()> {
    let mut routes = vec![(
        "runner",
        if forge { 18459 } else { 18458 },
        if forge { 18447 } else { 18446 },
    )];
    if forge {
        routes.push(("postgres", 18456, 18452));
        let registry = if env::var("E8_REPLAY").as_deref() == Ok("1") {
            env::var("E8_FORGE_REGISTRY_PORT")?.parse()?
        } else {
            18454
        };
        routes.push(("registry", 18457, registry));
    }
    let mut counters = Vec::new();
    for (name, port, target) in routes {
        let listener = TcpListener::bind((LOOPBACK, port))?;
        let bytes = Arc::new([AtomicU64::new(0), AtomicU64::new(0)]);
        counters.push((name, Arc::clone(&bytes)));
        thread::spawn(move || {
            for client in listener.incoming() {
                let bytes = Arc::clone(&bytes);
                thread::spawn(move || {
                    if let Err(e) = client.and_then(|client| relay(client, target, bytes)) {
                        eprintln!("{name} relay: {e}");
                    }
                });
            }
        });
    }
    for stream in UnixListener::bind("network.sock")?.incoming() {
        let mut stream = stream?;
        for (name, bytes) in &counters {
            if writeln!(
                stream,
                "{name}\t{}\t{}",
                bytes[0].load(Relaxed),
                bytes[1].load(Relaxed)
            )
            .is_err()
            {
                // A cancelled measurement must not bring down active tunnels.
                break;
            }
        }
    }
    Ok(())
}

fn main() -> Result<()> {
    if env::args().nth(1).as_deref() == Some("observer") {
        return resources_linux::observer(&env::args().nth(2).unwrap());
    }
    let forge = match env::var("E7_SIDE")?.as_str() {
        "ce" => false,
        "forge" => true,
        _ => return Err("E7_SIDE must be ce or forge".into()),
    };
    env::set_current_dir(env::var("E7_ROOT")?)?;
    match env::args().nth(1).as_deref() {
        Some("proxy") => proxy(forge),
        Some("measure") => measure(
            forge,
            env::args().nth(2).ok_or("missing duration")?.parse()?,
        ),
        _ => Err("expected proxy or measure SECONDS".into()),
    }
}

#[derive(Default, Copy, Clone, Debug)]
struct Sample {
    ticks: u64,
    pss: u64,
    read: u64,
    written: u64,
    rx: u64,
    tx: u64,
}
type Snapshot = BTreeMap<String, Sample>;

impl Sample {
    fn add(&mut self, s: &Self) {
        self.ticks += s.ticks;
        self.pss += s.pss;
        self.read += s.read;
        self.written += s.written;
        self.rx += s.rx;
        self.tx += s.tx;
    }
}

static STOP: AtomicBool = AtomicBool::new(false);
extern "C" fn stop(_: i32) {
    STOP.store(true, Relaxed);
}
unsafe extern "C" {
    fn signal(sig: i32, handler: extern "C" fn(i32)) -> usize;
    fn kill(pid: i32, sig: i32) -> i32;
}

struct Observer {
    child: Child,
    lines: io::Lines<BufReader<ChildStdout>>,
}

impl Observer {
    fn spawn(container: &str, name: &str) -> Result<Self> {
        // No changes to the measured containers. Use just their PID and net namespaces.
        let mut child = Command::new("docker")
            .args(["run", "-i", "--rm", "--read-only", "--pull=never"])
            // Read protected procfs counters (including sshd during UID
            // transitions) and TCP headers inside these disposable namespaces.
            .args([
                "--cap-drop=ALL",
                "--cap-add=SYS_PTRACE",
                "--cap-add=DAC_READ_SEARCH",
                "--cap-add=NET_RAW",
                "--security-opt=no-new-privileges",
            ])
            .arg(format!("--pid=container:{container}"))
            .arg(format!("--network=container:{container}"))
            .arg("--mount")
            .arg(format!(
                "type=bind,src={},dst=/monitor,ro",
                env::current_exe()?.display()
            ))
            .args([
                "--entrypoint=/monitor",
                "ruby:3.4.10-slim-trixie",
                "observer",
                name,
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?;
        let lines = BufReader::new(child.stdout.take().unwrap()).lines();
        Ok(Self { child, lines })
    }

    fn line(&mut self) -> Result<String> {
        Ok(self.lines.next().ok_or("lost service observer")??)
    }

    fn receive(&mut self, out: &mut Snapshot) -> Result<()> {
        loop {
            let line = self.line()?;
            if line == "." {
                return Ok(());
            }
            let (name, values) = line.split_once(' ').ok_or("invalid sample")?;
            let [ticks, pss, read, written, rx, tx] = numbers(values)?;
            out.entry(name.into()).or_default().add(&Sample {
                ticks,
                pss,
                read,
                written,
                rx,
                tx,
            });
        }
    }
}

fn numbers<const N: usize>(s: &str) -> Result<[u64; N]> {
    Ok(s.split_ascii_whitespace()
        .map(str::parse)
        .collect::<std::result::Result<Vec<_>, _>>()?
        .try_into()
        .map_err(|_| "invalid counter length")?)
}

fn network(tsv: &str) -> Result<Snapshot> {
    let mut out = Snapshot::new();
    for row in tsv.lines() {
        let (name, values) = row.split_once('\t').ok_or("invalid network counter")?;
        let [rx, tx] = numbers(values)?;
        out.insert(
            name.to_string(),
            Sample {
                rx,
                tx,
                ..Default::default()
            },
        );
    }
    Ok(out)
}

fn snapshot(
    roots: &resources_linux::Roots,
    observers: &mut [Observer],
    edge: u32,
    zombies: &mut resources_linux::Zombies,
) -> Result<Snapshot> {
    for observer in observers.iter_mut() {
        writeln!(observer.child.stdin.as_mut().unwrap())?;
    }
    let previous = fs::File::open("network.tsv")?;
    let inode = previous.metadata()?.ino();
    if unsafe { kill(edge as i32, 12) } != 0 {
        return Err(io::Error::last_os_error().into());
    }
    let mut data = String::new();
    UnixStream::connect("network.sock")?.read_to_string(&mut data)?;
    let tcp = network(&data)?;
    let mut sample = resources_linux::sample(roots, None, zombies)?;
    let deadline = Instant::now() + Duration::from_secs(3);
    while fs::metadata("network.tsv")?.ino() == inode {
        if Instant::now() > deadline {
            return Err("edge counters timed out".into());
        }
        thread::sleep(Duration::from_millis(2));
    }
    let proxy = network(&fs::read_to_string("network.tsv")?)?;
    sample.get_mut("proxy").unwrap().add(&proxy["edge"]);
    sample.get_mut("registry").unwrap().add(&proxy["registry"]);
    if let Some(server) = sample.get_mut("forge") {
        server.add(&proxy["http"]);
        server.add(&proxy["ssh"]);
        sample.get_mut("postgres").unwrap().add(&tcp["postgres"]);
        sample.get_mut("registry").unwrap().add(&tcp["registry"]);
    }
    let mut runner = tcp["runner"];
    std::mem::swap(&mut runner.rx, &mut runner.tx);
    sample.get_mut("runner").unwrap().add(&runner);
    for counter in tcp.values() {
        sample.get_mut("tcp").unwrap().add(counter);
    }
    for observer in observers {
        observer.receive(&mut sample)?;
    }
    let mut total = Sample::default();
    for service in sample.values() {
        total.add(service);
    }
    sample.insert("total".into(), total);
    Ok(sample)
}

fn summary(first: Sample, last: Sample, mem: &[u64], hz: u64, elapsed: u64) -> Result<String> {
    let delta = |a: u64, b: u64| b.checked_sub(a).ok_or("process counter decreased");
    let cpu = delta(first.ticks, last.ticks)? * 1000 / hz;
    let peak = mem.iter().max().ok_or("no samples")?;
    let mean = mem.iter().sum::<u64>() / mem.len() as u64;
    let cores = cpu as f64 / elapsed as f64;
    let read = delta(first.read, last.read)?;
    let write = delta(first.written, last.written)?;
    let rx = delta(first.rx, last.rx)?;
    let tx = delta(first.tx, last.tx)?;
    Ok(format!(
        r#"{{"cpu_ms":{cpu},"cpu_cores":{cores:.6},"peak_pss_bytes":{peak},"mean_pss_bytes":{mean},"disk_read_bytes":{read},"disk_write_bytes":{write},"tcp_rx_bytes":{rx},"tcp_tx_bytes":{tx}}}"#
    ))
}

fn report(
    samples: &[Snapshot],
    hz: u64,
    elapsed: u64,
    periodic_ms: u64,
    offsets: &[u64],
) -> Result<String> {
    if offsets.len() + 1 != samples.len() || offsets.is_empty() {
        return Err("missing process snapshot offsets".into());
    }
    let first = &samples[0];
    let last = samples.last().unwrap();
    let mut results = BTreeMap::new();
    if samples.iter().any(|sample| !sample.keys().eq(first.keys())) {
        return Err("measured service list changed".into());
    }
    for (name, end) in last {
        if !name.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-') {
            return Err("invalid service name".into());
        }
        let memory: Vec<_> = samples
            .iter()
            .filter_map(|s| s.get(name).map(|p| p.pss))
            .collect();
        let start = first[name];
        let json =
            summary(start, *end, &memory, hz, elapsed).map_err(|e| format!("{name}: {e}"))?;
        results.insert(name.clone(), json);
    }
    let total = results.remove("total").ok_or("no total")?;
    let services = results
        .into_iter()
        .map(|(name, data)| format!(r#""{name}":{data}"#))
        .collect::<Vec<_>>()
        .join(",");
    Ok(format!(
        r#"{{"elapsed_ms":{elapsed},"periodic_ms":{periodic_ms},"periodic_offsets_ms":{offsets:?},"samples":{},"clock_ticks_per_second":{hz},"total":{total},"services":{{{services}}}}}"#,
        samples.len()
    ))
}

fn pid(name: &str) -> Result<u32> {
    let pid = fs::read_to_string(format!("{name}.pid"))?
        .lines()
        .next()
        .ok_or("empty PID file")?
        .parse::<u32>()?;
    if pid <= 1 || pid > i32::MAX as u32 {
        return Err("invalid service PID".into());
    }
    Ok(pid)
}

fn barrier(ready: &str, stamp_file: &str) -> Result<()> {
    let path = std::path::PathBuf::from(env::var("E7_RUN")?).join(stamp_file);
    fs::write(ready, "ready\n")?;
    let deadline = Instant::now() + Duration::from_secs(120);
    let stamp = loop {
        if let Ok(value) = fs::read_to_string(&path)
            && let Ok(ms) = value.trim().parse::<u64>()
        {
            break ms;
        }
        if Instant::now() > deadline {
            return Err(format!("{stamp_file} barrier timed out").into());
        }
        thread::sleep(Duration::from_millis(5));
    };
    thread::sleep(
        (SystemTime::UNIX_EPOCH + Duration::from_millis(stamp)).duration_since(SystemTime::now())?,
    );
    Ok(())
}

fn measure(forge: bool, seconds: u64) -> Result<()> {
    if unsafe { signal(10, stop) } == usize::MAX {
        return Err(io::Error::last_os_error().into());
    }
    let hz = Command::new("getconf").arg("CLK_TCK").output()?.stdout;
    let hz = std::str::from_utf8(&hz)?.trim().parse::<u64>()?;
    let mut roots = resources_linux::Roots::new();
    for service in ["runner", "proxy", "registry", "tcp"] {
        roots.insert(pid(service)?, service.to_owned());
    }
    let edge = pid("proxy")?;
    if !fs::read_to_string(format!("/proc/{edge}/cmdline"))?
        .split('\0')
        .any(|arg| arg.ends_with("edge.cjs"))
    {
        return Err("wrong proxy PID".into());
    }
    let mut observers = vec![];
    if forge {
        roots.insert(pid("postgres")?, "postgres".into());
        roots.insert(pid("forge")?, "forge".into());
    } else {
        observers.push(Observer::spawn(&env::var("E7_CE_CONTAINER")?, "omnibus")?);
        observers.push(Observer::spawn(
            &env::var("E7_SSH_CONTAINER")?,
            "ssh-forward",
        )?);
        for observer in &mut observers {
            if observer.line()? != "ready" {
                return Err("observer startup failed".into());
            }
        }
    }
    let mut zombies = resources_linux::Zombies::new();
    snapshot(&roots, &mut observers, edge, &mut zombies)?;
    barrier("resources.ready", "resources.start")?;
    let start = Instant::now();
    let mut samples = vec![];
    let mut offsets = vec![];
    let (periodic_ms, elapsed) = loop {
        let poll = start.elapsed();
        let done = STOP.load(Relaxed) || (seconds != 0 && poll.as_secs() >= seconds);
        let now = if done {
            // One observer can still be collecting a sample when the other
            // sees SIGUSR1. Rendezvous before requesting the last snapshot.
            barrier("resources.ending", "resources.stop")?;
            start.elapsed()
        } else {
            offsets.push(poll.as_millis() as u64);
            poll
        };
        samples.push(snapshot(&roots, &mut observers, edge, &mut zombies)?);
        if done {
            break (poll.as_millis() as u64, now.as_millis() as u64);
        }
        let next = start + Duration::from_secs(now.as_secs() + 1);
        while Instant::now() < next && !STOP.load(Relaxed) {
            thread::sleep(
                next.saturating_duration_since(Instant::now())
                    .min(Duration::from_millis(5)),
            );
        }
    };
    for observer in &mut observers {
        observer.child.stdin.take();
    }
    for observer in &mut observers {
        if !observer.child.wait()?.success() {
            return Err("observer failed".into());
        }
    }
    if elapsed == 0 || samples.len() < 2 {
        return Err("invalid interval".into());
    }
    println!("{}", report(&samples, hz, elapsed, periodic_ms, &offsets)?);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn proc_scan_forgets_reaped_children_and_resamples_reused_pids() -> Result<()> {
        let pid = std::process::id();
        let roots = resources_linux::Roots::from([(pid, "self".to_owned())]);
        let ino = fs::metadata("/proc/self")?.ino();
        let mut zombies = resources_linux::Zombies::from([(pid, ino + 1)]);
        let mut child = Command::new("true").spawn()?;
        let id = child.id();
        let start = Instant::now();
        while !fs::read_to_string(format!("/proc/{id}/stat"))?.contains(") Z ")
            && start.elapsed() < Duration::from_secs(5)
        {
            thread::sleep(Duration::from_millis(5));
        }
        let first = resources_linux::sample(&roots, None, &mut zombies);
        child.wait()?;
        assert!(first?["self"].pss > 0);
        assert!(zombies.iter().any(|&(p, _)| p == id));
        assert!(!zombies.contains(&(pid, ino + 1)));
        let second = resources_linux::sample(&roots, None, &mut zombies)?;
        assert!(second["self"].pss > 0);
        assert!(!zombies.iter().any(|&(p, _)| p == id));
        Ok(())
    }

    #[test]
    fn short_lived_tcp_stream_includes_response_after_client_half_close() {
        let backend = TcpListener::bind((LOOPBACK, 0)).unwrap();
        let relay_port = TcpListener::bind((LOOPBACK, 0)).unwrap();
        let port = backend.local_addr().unwrap().port();
        let bytes = Arc::new([AtomicU64::default(), AtomicU64::default()]);
        let mut client = TcpStream::connect(relay_port.local_addr().unwrap()).unwrap();
        thread::scope(|s| {
            s.spawn(|| relay(relay_port.accept().unwrap().0, port, Arc::clone(&bytes)).unwrap());
            client.write_all(b"query").unwrap();
            client.shutdown(Shutdown::Write).unwrap();
            let mut server = backend.accept().unwrap().0;
            let mut request = String::new();
            server.read_to_string(&mut request).unwrap();
            assert_eq!(request, "query");
            server.write_all(b"answer").unwrap();
            server.shutdown(Shutdown::Write).unwrap();
            let mut response = String::new();
            client.read_to_string(&mut response).unwrap();
            assert_eq!(response, "answer");
        });
        assert_eq!(bytes[0].load(Relaxed), 5);
        assert_eq!(bytes[1].load(Relaxed), 6);
    }

    #[test]
    fn periodic_offsets_exclude_the_final_barrier_snapshot() -> Result<()> {
        let samples = vec![Snapshot::from([("total".into(), Sample::default())]); 3];
        let result = report(&samples, 100, 3100, 2005, &[0, 1008])?;
        assert!(result.contains(r#""elapsed_ms":3100,"periodic_ms":2005"#));
        assert!(result.contains(r#""periodic_offsets_ms":[0, 1008],"samples":3"#));
        assert!(report(&samples, 100, 3100, 2005, &[0]).is_err());
        Ok(())
    }

    #[test]
    fn counter_reset_invalidates_interval() {
        let s = Sample {
            ticks: 25,
            ..Default::default()
        };
        let result = summary(Sample::default(), s, &[11, 7], 100, 2000).unwrap();
        assert!(result.contains(r#""cpu_cores":0.125000"#));
        assert!(result.contains(r#""peak_pss_bytes":11,"mean_pss_bytes":9"#));
        assert!(summary(s, Sample::default(), &[11, 7], 100, 2000).is_err());
    }
}
