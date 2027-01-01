use anstyle_parse::{Params, Perform};
use serde_json::{Value, json};

const COLORS: [&str; 8] = [
    "black", "red", "green", "yellow", "blue", "magenta", "cyan", "white",
];
const EFFECTS: [&str; 5] = [
    "term-bold",
    "term-italic",
    "term-underline",
    "term-conceal",
    "term-cross",
];

#[derive(Default)]
struct Style {
    fg: Option<String>,
    bg: Option<String>,
    effects: u8,
}

impl Style {
    fn class_names(&self) -> String {
        let effects = EFFECTS
            .iter()
            .enumerate()
            .filter_map(|(index, &name)| (self.effects & (1 << index) != 0).then_some(name));
        self.fg
            .as_deref()
            .into_iter()
            .chain(self.bg.as_deref())
            .chain(effects)
            .collect::<Vec<_>>()
            .join(" ")
    }

    fn apply(&mut self, params: &Params) {
        let mut codes = params.iter().flatten().copied();
        while let Some(code) = codes.next() {
            match code {
                0 => *self = Self::default(),
                1 => self.effects |= 1,
                3 => self.effects |= 2,
                4 => self.effects |= 4,
                8 => self.effects |= 8,
                9 => self.effects |= 16,
                21 | 22 => self.effects &= !1,
                23 => self.effects &= !2,
                24 => self.effects &= !4,
                28 => self.effects &= !8,
                29 => self.effects &= !16,
                30..=37 => self.fg = Some(color("fg", false, code - 30)),
                40..=47 => self.bg = Some(color("bg", false, code - 40)),
                90..=97 => self.fg = Some(color("fg", true, code - 90)),
                100..=107 => self.bg = Some(color("bg", true, code - 100)),
                39 | 99 => self.fg = None,
                49 | 109 => self.bg = None,
                38 | 48 => match codes.next() {
                    Some(5) => {
                        if let Some(index @ 0..=255) = codes.next() {
                            if code == 38 {
                                self.fg = Some(format!("xterm-fg-{index}"));
                            } else {
                                self.bg = Some(format!("xterm-bg-{index}"));
                            }
                        }
                    }
                    Some(2) => {
                        // The stock log stylesheet does not support arbitrary RGB colors.
                        codes.nth(2);
                    }
                    _ => {}
                },
                _ => {}
            }
        }
    }
}

fn color(kind: &str, bright: bool, index: u16) -> String {
    let intensity = if bright { "l-" } else { "" };
    format!("term-{kind}-{intensity}{}", COLORS[usize::from(index)])
}

#[derive(Default)]
pub(super) struct Text {
    current: String,
    segments: Vec<Value>,
    style: Style,
    carriage_return: bool,
}

impl Text {
    fn flush_segment(&mut self) {
        if self.current.is_empty() {
            return;
        }
        let mut segment = json!({"text": std::mem::take(&mut self.current)});
        let class_names = self.style.class_names();
        if !class_names.is_empty() {
            segment["style"] = class_names.into();
        }
        self.segments.push(segment);
    }

    pub(super) fn finish_line(&mut self) -> Vec<Value> {
        self.carriage_return = false;
        self.flush_segment();
        std::mem::take(&mut self.segments)
    }
}

impl Perform for Text {
    fn print(&mut self, text: char) {
        if std::mem::take(&mut self.carriage_return) {
            self.current.clear();
            self.segments.clear();
        }
        self.current.push(text);
    }

    fn execute(&mut self, byte: u8) {
        match byte {
            b'\r' => self.carriage_return = true,
            b'\t' => self.print('\t'),
            _ => {}
        }
    }

    fn csi_dispatch(&mut self, params: &Params, intermediates: &[u8], ignore: bool, action: u8) {
        if !ignore && intermediates.is_empty() && action == b'm' {
            self.flush_segment();
            self.style.apply(params);
        }
    }
}
