//! Keeps the client's requests to VK at a person's pace. A browser tab
//! never fires a dozen API calls in one second, and VK's own limit for a
//! user is three a second; bursts like that look like a bot and can get
//! the account frozen. Every request to VK waits here for its turn:
//!
//! - at most `PER_SECOND` requests start within any second;
//! - background fills (album names, release titles, dates) go one at a
//!   time, at least `BACKGROUND_GAP` apart, and only while nothing the
//!   user is waiting for has just gone out;
//! - urgent requests (the search field's suggestions, which the user
//!   watches while typing) take the first free slot ahead of every other
//!   request waiting here, so a search's own requests never hold them up.
//!
//! Waiting happens on the worker threads that send requests, never on the
//! UI thread.
use std::{
    cell::Cell,
    collections::VecDeque,
    sync::Mutex,
    time::{Duration, Instant},
};

/// Requests that may start within one second.
const PER_SECOND: usize = 3;
const WINDOW: Duration = Duration::from_secs(1);
/// Between two background requests.
const BACKGROUND_GAP: Duration = Duration::from_millis(1200);
/// A background request waits this long after anything else.
const BACKGROUND_YIELD: Duration = Duration::from_millis(600);
/// How often a request standing aside for an urgent one looks again.
const URGENT_YIELD: Duration = Duration::from_millis(10);

#[derive(Default)]
struct Pacer {
    /// Starts within the last second, oldest first.
    recent: VecDeque<Instant>,
    last_foreground: Option<Instant>,
    last_background: Option<Instant>,
    /// Urgent requests waiting for their slot.
    urgent_waiting: usize,
}

/// How a request stands in line.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Kind {
    Background,
    Foreground,
    Urgent,
}

impl Pacer {
    /// When a request of this kind may start, at the earliest.
    fn earliest(&mut self, now: Instant, kind: Kind) -> Instant {
        let background = kind == Kind::Background;
        while self
            .recent
            .front()
            .is_some_and(|start| now.duration_since(*start) >= WINDOW)
        {
            self.recent.pop_front();
        }
        // Background requests leave one slot of the second free.
        let limit = if background {
            PER_SECOND - 1
        } else {
            PER_SECOND
        };
        let mut at = if self.recent.len() >= limit {
            self.recent[self.recent.len() - limit] + WINDOW
        } else {
            now
        };
        if background {
            if let Some(last) = self.last_background {
                at = at.max(last + BACKGROUND_GAP);
            }
            if let Some(last) = self.last_foreground {
                at = at.max(last + BACKGROUND_YIELD);
            }
        }
        // Everything else stands aside while an urgent request waits.
        if kind != Kind::Urgent && self.urgent_waiting > 0 {
            at = at.max(now + URGENT_YIELD);
        }
        at.max(now)
    }

    fn start(&mut self, now: Instant, kind: Kind) {
        self.recent.push_back(now);
        if kind == Kind::Background {
            self.last_background = Some(now);
        } else {
            self.last_foreground = Some(now);
        }
    }
}

static PACER: Mutex<Option<Pacer>> = Mutex::new(None);

thread_local! {
    static BACKGROUND: Cell<bool> = const { Cell::new(false) };
    static URGENT: Cell<bool> = const { Cell::new(false) };
}

/// Runs `work` with its requests to VK counted as a background fill.
pub fn background<R>(work: impl FnOnce() -> R) -> R {
    let before = BACKGROUND.with(|flag| flag.replace(true));
    let result = work();
    BACKGROUND.with(|flag| flag.set(before));
    result
}

/// Runs `work` with its requests to VK counted as urgent: they go before
/// any other request waiting for its turn.
pub fn urgent<R>(work: impl FnOnce() -> R) -> R {
    let before = URGENT.with(|flag| flag.replace(true));
    let result = work();
    URGENT.with(|flag| flag.set(before));
    result
}

/// Waits until a request to VK may start, then counts it.
pub fn wait() {
    // Tests talk to local fixtures, not VK.
    if cfg!(test) {
        return;
    }
    let kind = if URGENT.with(Cell::get) {
        Kind::Urgent
    } else if BACKGROUND.with(Cell::get) {
        Kind::Background
    } else {
        Kind::Foreground
    };
    let mut waited = Duration::ZERO;
    let mut queued = false;
    loop {
        let now = Instant::now();
        let at = {
            let Ok(mut guard) = PACER.lock() else { return };
            let pacer = guard.get_or_insert_with(Pacer::default);
            let at = pacer.earliest(now, kind);
            if at <= now {
                if queued {
                    pacer.urgent_waiting -= 1;
                }
                pacer.start(now, kind);
                if waited >= Duration::from_millis(200) {
                    crate::diagnostics::event(
                        "vk-pace",
                        &format!(
                            "{} request waited ms={}",
                            match kind {
                                Kind::Background => "background",
                                Kind::Foreground => "request",
                                Kind::Urgent => "urgent",
                            },
                            waited.as_millis()
                        ),
                    );
                }
                return;
            }
            if kind == Kind::Urgent && !queued {
                queued = true;
                pacer.urgent_waiting += 1;
            }
            at
        };
        let pause = at - now;
        std::thread::sleep(pause);
        waited += pause;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn three_a_second_and_background_fills_one_at_a_time_after_the_rest() {
        let mut pacer = Pacer::default();
        let t0 = Instant::now();
        let ms = |n: u64| t0 + Duration::from_millis(n);
        // Three go at once; the fourth waits for the first to be a second old.
        for _ in 0..3 {
            assert_eq!(pacer.earliest(t0, Kind::Foreground), t0);
            pacer.start(t0, Kind::Foreground);
        }
        assert_eq!(pacer.earliest(ms(10), Kind::Foreground), ms(1000));
        pacer.start(ms(1000), Kind::Foreground);
        // A background fill also waits for the user's requests to settle.
        assert!(pacer.earliest(ms(1000), Kind::Background) >= ms(1600));
        let at = pacer.earliest(ms(1700), Kind::Background);
        pacer.start(at, Kind::Background);
        // The next one only after the gap, even with the second free.
        assert_eq!(pacer.earliest(at, Kind::Background), at + BACKGROUND_GAP);
        // A user's request does not wait for background fills.
        assert_eq!(
            pacer.earliest(at + Duration::from_millis(5), Kind::Foreground),
            at + Duration::from_millis(5)
        );
    }

    #[test]
    fn an_urgent_request_takes_the_first_free_slot_before_the_rest() {
        let mut pacer = Pacer::default();
        let t0 = Instant::now();
        let ms = |n: u64| t0 + Duration::from_millis(n);
        for _ in 0..3 {
            pacer.start(t0, Kind::Foreground);
        }
        // A search's request and the suggestions both wait for the slot
        // that frees at one second.
        assert_eq!(pacer.earliest(ms(100), Kind::Foreground), ms(1000));
        assert_eq!(pacer.earliest(ms(100), Kind::Urgent), ms(1000));
        pacer.urgent_waiting += 1;
        // While the suggestions wait, the other stands aside even when its
        // time comes; the suggestions take the slot.
        assert!(pacer.earliest(ms(1000), Kind::Foreground) > ms(1000));
        assert!(pacer.earliest(ms(1000), Kind::Background) > ms(1000));
        assert_eq!(pacer.earliest(ms(1000), Kind::Urgent), ms(1000));
        pacer.urgent_waiting -= 1;
        pacer.start(ms(1000), Kind::Urgent);
        // Then the rest go as before.
        assert_eq!(pacer.earliest(ms(1000), Kind::Foreground), ms(1000));
    }

    #[test]
    fn urgent_marks_only_the_work_it_wraps() {
        assert!(!URGENT.with(Cell::get));
        let inside = urgent(|| URGENT.with(Cell::get));
        assert!(inside);
        assert!(!URGENT.with(Cell::get));
    }

    #[test]
    fn background_marks_only_the_work_it_wraps() {
        assert!(!BACKGROUND.with(Cell::get));
        let inside = background(|| BACKGROUND.with(Cell::get));
        assert!(inside);
        assert!(!BACKGROUND.with(Cell::get));
    }
}
