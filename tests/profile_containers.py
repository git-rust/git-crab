"""Sample CPU ticks and resident memory for a named container stack while a workload runs."""
import argparse
from contextlib import suppress
import concurrent.futures
import json
import math
from pathlib import Path
import statistics
import subprocess
import time

# /proc/<pid>/stat fields after the comm field begin with state, ppid.
# Include only PID 1 and its descendants. Docker exec and its sampler are independent process trees.
SAMPLE = r"""
ticks=$(getconf CLK_TCK) || exit 1
page=$(getconf PAGESIZE) || exit 1
for stat in /proc/[0-9]*/stat; do
  if IFS= read -r line < "$stat" 2>/dev/null; then printf '%s\n' "$line"; fi
done | awk -v ticks="$ticks" -v page="$page" '
{
  pid=$1
  sub(/^.*\) /,"")
  parent[pid]=$2
  cpu[pid]=$12+$13+$14+$15
  rss[pid]=$22
}
END {
  for (pid in parent) {
    p=pid
    while (p>1 && (p in parent)) p=parent[p]
    if (p==1) { total_cpu+=cpu[pid]; total_rss+=rss[pid]; processes++ }
  }
  if (!processes) exit 1
  printf "%.4f %.4f %d\n",total_cpu/ticks,total_rss*page/1048576,processes
}'
"""


def sample(name):
    raw=subprocess.check_output(["docker","exec","--user","0",name,"sh","-c",SAMPLE],text=True,timeout=8,
                                stderr=subprocess.DEVNULL)
    cpu,rss,processes=raw.split()
    return {"cpu_seconds":float(cpu),"rss_sum_mib":float(rss),"processes":int(processes)}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--containers",nargs="+",required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--interval",type=float,default=1.0)
    parser.add_argument("command",nargs=argparse.REMAINDER)
    args=parser.parse_args()
    cmd=args.command[1:] if args.command[:1]==["--"] else args.command
    if not cmd or args.interval<=0:parser.error("Supply a workload command after -- and a positive interval.")
    started=time.monotonic()
    def collect():
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(args.containers)) as pool:
            data=dict(zip(args.containers,pool.map(sample,args.containers)))
        return {"t_s":round(time.monotonic()-started,3),"containers":data}
    rows=[collect()]
    with subprocess.Popen(cmd) as workload:
        while workload.poll() is None:
            with suppress(subprocess.TimeoutExpired):
                workload.wait(timeout=args.interval)
            rows.append(collect())
        code=workload.returncode
    rss=[sum(c["rss_sum_mib"] for c in row["containers"].values()) for row in rows]
    cpu=sum(rows[-1]["containers"][name]["cpu_seconds"]-rows[0]["containers"][name]["cpu_seconds"] for name in args.containers)
    result={"containers":args.containers,"interval_s":args.interval,"samples":rows,
            "wall_s":round(rows[-1]["t_s"]-rows[0]["t_s"],3),"cpu_s":round(cpu,3),
            "summed_rss_mib":{"p50":round(statistics.median(rss),2),"p95":round(sorted(rss)[math.ceil(len(rss)*.95)-1],2),"peak_sample":round(max(rss),2)},
            "method":"Per-PID CPU including waited-for children and summed resident pages from /proc/stat, rooted at each service container PID 1. RSS includes shared mappings multiple times. Client is outside the measured stacks.","exit":code}
    args.output.write_text(json.dumps(result,indent=2)+"\n")
    return code


if __name__=="__main__":
    raise SystemExit(main())
