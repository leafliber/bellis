//! 非阻塞拟真鼠标轨迹与拖拽状态机：由 `Control::run_scheduler` 按纳秒定时步进，绝不阻塞控制锁。

use std::collections::VecDeque;

use super::plan::{Outcomes, nanos};
use super::state::State;
use super::{Limits, Notices};
use crate::capture::FrameStatus;
use crate::clock;
use crate::input::{Inject, Momentary};
use crate::protocol::{
    ActionOutcome, Drag, DropReason, Dropped, Executed, MouseButton, ReleaseReason, Uncertain,
};

const MS: u64 = 1_000_000;
const STEP_NS: u64 = 10 * MS;
const HOVER_SETTLE_NS: u64 = 30 * MS;
const SCROLL_SETTLE_NS: u64 = 25 * MS;
const DRAG_PRESS_HOLD_NS: u64 = 70 * MS;
const DRAG_RELEASE_SETTLE_NS: u64 = 95 * MS;
const DRAG_SAFETY_MARGIN_NS: u64 = 500 * MS;
const MIN_GLIDE_DISTANCE_PX: f64 = 2.0;

#[derive(Clone, Copy, Debug)]
pub(super) struct Waypoint {
    pub(super) at_ns: u64,
    pub(super) x: i32,
    pub(super) y: i32,
}

#[derive(Clone, Copy, Debug)]
pub(super) enum PointerFinish {
    Click {
        x: u32,
        y: u32,
        button: MouseButton,
    },
    Scroll {
        notches: i32,
    },
    DragPress {
        from: (u32, u32),
        to: (u32, u32),
        button: MouseButton,
        duration_ns: u64,
    },
    DragRelease,
}

#[derive(Debug)]
pub(super) struct PointerOp {
    pub(super) block_seq: u64,
    pub(super) action_id: u64,
    pub(super) base_frame: u64,
    pub(super) waypoints: VecDeque<Waypoint>,
    pub(super) finish_at_ns: u64,
    pub(super) finish: PointerFinish,
}

#[derive(Clone, Copy)]
struct CurveSpec {
    start_ns: u64,
    duration_ns: u64,
    seed: u64,
    arc_scale: f64,
    max_arc_px: f64,
    max_steps: u64,
}

impl PointerOp {
    pub(super) fn next_at_ns(&self) -> u64 {
        self.waypoints
            .front()
            .map_or(self.finish_at_ns, |wp| wp.at_ns)
    }

    pub(super) fn is_dragging(&self) -> bool {
        matches!(self.finish, PointerFinish::DragRelease)
    }

    pub(super) fn click(
        block_seq: u64,
        base_frame: u64,
        from: (i32, i32),
        click: &crate::protocol::Click,
        now: u64,
    ) -> Option<Self> {
        let to = (to_i32(click.x), to_i32(click.y));
        let (waypoints, arrive) = approach_path(from, to, now, seed(click.id, now, from, to))?;
        Some(Self {
            block_seq,
            action_id: click.id,
            base_frame,
            waypoints,
            finish_at_ns: arrive.saturating_add(HOVER_SETTLE_NS),
            finish: PointerFinish::Click {
                x: click.x,
                y: click.y,
                button: click.button,
            },
        })
    }

    pub(super) fn scroll(
        block_seq: u64,
        base_frame: u64,
        from: (i32, i32),
        scroll: &crate::protocol::Scroll,
        now: u64,
    ) -> Option<Self> {
        let to = (to_i32(scroll.x), to_i32(scroll.y));
        let (waypoints, arrive) = approach_path(from, to, now, seed(scroll.id, now, from, to))?;
        Some(Self {
            block_seq,
            action_id: scroll.id,
            base_frame,
            waypoints,
            finish_at_ns: arrive.saturating_add(SCROLL_SETTLE_NS),
            finish: PointerFinish::Scroll {
                notches: scroll.notches,
            },
        })
    }

    pub(super) fn drag(
        block_seq: u64,
        base_frame: u64,
        cursor: Option<(i32, i32)>,
        drag: &Drag,
        now: u64,
    ) -> Self {
        let start = (to_i32(drag.from_x), to_i32(drag.from_y));
        let (waypoints, finish_at_ns) = cursor
            .and_then(|from| approach_path(from, start, now, seed(drag.id, now, from, start)))
            .map_or((VecDeque::new(), now), |(wps, arrive)| {
                (wps, arrive.saturating_add(HOVER_SETTLE_NS))
            });
        Self {
            block_seq,
            action_id: drag.id,
            base_frame,
            waypoints,
            finish_at_ns,
            finish: PointerFinish::DragPress {
                from: (drag.from_x, drag.from_y),
                to: (drag.to_x, drag.to_y),
                button: drag.button,
                duration_ns: u64::from(drag.duration_ms).saturating_mul(MS),
            },
        }
    }
}

fn to_i32(value: u32) -> i32 {
    i32::try_from(value).unwrap_or(i32::MAX)
}

fn splitmix64(mut x: u64) -> u64 {
    x = x.wrapping_add(0x9E37_79B9_7F4A_7C15);
    x = (x ^ (x >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    x ^ (x >> 31)
}

fn seed(action_id: u64, now: u64, from: (i32, i32), to: (i32, i32)) -> u64 {
    let packed = (u64::from(from.0.cast_unsigned()) << 32) ^ u64::from(from.1.cast_unsigned());
    let dest = (u64::from(to.0.cast_unsigned()) << 32) ^ u64::from(to.1.cast_unsigned());
    splitmix64(action_id ^ now.rotate_left(13) ^ packed ^ dest.rotate_right(7))
}

fn min_jerk(u: f64) -> f64 {
    let u2 = u * u;
    let u3 = u2 * u;
    u3 * (10.0 + u * (-15.0 + 6.0 * u))
}

#[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
fn approach_duration_ns(dist: f64) -> u64 {
    let ms = (65.0 + dist * 0.22).clamp(70.0, 380.0);
    (ms.round() as u64).saturating_mul(MS)
}

#[allow(clippy::cast_possible_truncation, clippy::cast_precision_loss)]
fn build_curve_waypoints(from: (i32, i32), to: (i32, i32), spec: CurveSpec) -> VecDeque<Waypoint> {
    let dx = f64::from(to.0) - f64::from(from.0);
    let dy = f64::from(to.1) - f64::from(from.1);
    let dist = dx.hypot(dy);
    if dist <= MIN_GLIDE_DISTANCE_PX {
        return VecDeque::new();
    }
    let steps = (spec.duration_ns / STEP_NS).clamp(2, spec.max_steps);
    let unit_rand = ((spec.seed >> 11) as f64) * (1.0 / ((1_u64 << 53) as f64));
    let sign = if spec.seed & 1 == 0 { 1.0 } else { -1.0 };
    let mag = if dist >= 40.0 {
        0.25 + 0.75 * unit_rand
    } else {
        unit_rand
    };
    let bow = sign * mag * (dist * spec.arc_scale).min(spec.max_arc_px);
    let ctrl_x = f64::midpoint(f64::from(from.0), f64::from(to.0)) - (dy / dist) * bow;
    let ctrl_y = f64::midpoint(f64::from(from.1), f64::from(to.1)) + (dx / dist) * bow;

    let mut out = VecDeque::with_capacity(usize::try_from(steps).unwrap_or(64));
    for step in 1..=steps {
        let at_ns = spec
            .start_ns
            .saturating_add(spec.duration_ns.saturating_mul(step) / steps);
        let (x, y) = if step == steps {
            to
        } else {
            let u = (step as f64) / (steps as f64);
            let s = min_jerk(u);
            let inv = 1.0 - s;
            let px =
                inv * inv * f64::from(from.0) + 2.0 * inv * s * ctrl_x + s * s * f64::from(to.0);
            let py =
                inv * inv * f64::from(from.1) + 2.0 * inv * s * ctrl_y + s * s * f64::from(to.1);
            (px.round() as i32, py.round() as i32)
        };
        out.push_back(Waypoint { at_ns, x, y });
    }
    out
}

fn approach_path(
    from: (i32, i32),
    to: (i32, i32),
    now: u64,
    curve_seed: u64,
) -> Option<(VecDeque<Waypoint>, u64)> {
    let dist = (f64::from(to.0) - f64::from(from.0)).hypot(f64::from(to.1) - f64::from(from.1));
    if dist <= MIN_GLIDE_DISTANCE_PX {
        return None;
    }
    let duration_ns = approach_duration_ns(dist);
    let waypoints = build_curve_waypoints(
        from,
        to,
        CurveSpec {
            start_ns: now,
            duration_ns,
            seed: curve_seed,
            arc_scale: 0.12,
            max_arc_px: 36.0,
            max_steps: 48,
        },
    );
    if waypoints.is_empty() {
        return None;
    }
    Some((waypoints, now.saturating_add(duration_ns)))
}

impl State {
    pub(super) fn step_pointer(
        &mut self,
        now: u64,
        frames: &FrameStatus,
        limits: &Limits,
        notices: &mut Notices,
    ) {
        if self.input_unavailable() {
            return;
        }
        loop {
            let Some(next_at) = self.pointer.as_ref().map(PointerOp::next_at_ns) else {
                return;
            };
            if next_at > now {
                return;
            }
            let Some(producer) = self.current_producer() else {
                self.release_current(ReleaseReason::ProducerChanged, notices);
                return;
            };
            if let Err(reason) = self.authority(&producer, now, frames, limits) {
                self.release_current(reason, notices);
                return;
            }
            let mut op = self.pointer.take().expect("pointer checked");
            if let Some(wp) = op.waypoints.front().copied()
                && wp.at_ns <= now
            {
                op.waypoints.pop_front();
                match self.ledger.move_cursor(wp.x, wp.y) {
                    Inject::Done => {
                        self.pointer = Some(op);
                        continue;
                    }
                    Inject::FocusLost | Inject::FocusChanged => {
                        self.abort_pointer(&op, ReleaseReason::FocusLost, false, notices);
                        return;
                    }
                    Inject::Blocked => {
                        self.abort_pointer(&op, ReleaseReason::InjectionBlocked, true, notices);
                        return;
                    }
                }
            }
            if op.finish_at_ns > now {
                self.pointer = Some(op);
                return;
            }
            self.finish_pointer(&op, now, frames, notices);
        }
    }

    fn finish_pointer(
        &mut self,
        op: &PointerOp,
        now: u64,
        frames: &FrameStatus,
        notices: &mut Notices,
    ) {
        let producer = self.current_producer();
        if !op.is_dragging() && frames.geometry_changed_since(op.base_frame) {
            let mut out = Outcomes::default();
            out.add(
                op.block_seq,
                ActionOutcome::Dropped(Dropped {
                    id: op.action_id,
                    reason: DropReason::GeometryChanged,
                }),
            );
            out.emit(producer.as_ref(), notices);
            return;
        }
        match op.finish {
            PointerFinish::Click { x, y, button } => {
                let lift_ns = self
                    .policy
                    .as_ref()
                    .map_or(now, |p| now.saturating_add(nanos(p.press_duration())));
                let res = self
                    .ledger
                    .begin_momentary(Momentary::Click { x, y, button }, lift_ns);
                self.complete_pointer_inject(op, now, res, notices);
            }
            PointerFinish::Scroll { notches } => {
                let res = self.ledger.scroll_here(notches);
                self.complete_pointer_inject(op, now, res, notices);
            }
            PointerFinish::DragPress {
                from,
                to,
                button,
                duration_ns,
            } => self.begin_drag_press(op, from, to, button, duration_ns, now, notices),
            PointerFinish::DragRelease => {
                if self.ledger.lift_momentary_now() {
                    self.record_pointer_executed(op.block_seq, op.action_id, now, notices);
                } else {
                    self.abort_pointer(op, ReleaseReason::InjectionBlocked, true, notices);
                }
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn begin_drag_press(
        &mut self,
        op: &PointerOp,
        from: (u32, u32),
        to: (u32, u32),
        button: MouseButton,
        duration_ns: u64,
        now: u64,
        notices: &mut Notices,
    ) {
        let move_start = now.saturating_add(DRAG_PRESS_HOLD_NS);
        let safety_lift = move_start
            .saturating_add(duration_ns)
            .saturating_add(DRAG_SAFETY_MARGIN_NS);
        let res = self.ledger.begin_momentary(
            Momentary::Click {
                x: from.0,
                y: from.1,
                button,
            },
            safety_lift,
        );
        if matches!(res, Inject::Done) {
            let start = (to_i32(from.0), to_i32(from.1));
            let end = (to_i32(to.0), to_i32(to.1));
            let waypoints = build_curve_waypoints(
                start,
                end,
                CurveSpec {
                    start_ns: move_start,
                    duration_ns,
                    seed: seed(op.action_id, now, start, end),
                    arc_scale: 0.05,
                    max_arc_px: 18.0,
                    max_steps: 120,
                },
            );
            self.pointer = Some(PointerOp {
                block_seq: op.block_seq,
                action_id: op.action_id,
                base_frame: op.base_frame,
                waypoints,
                finish_at_ns: move_start
                    .saturating_add(duration_ns)
                    .saturating_add(DRAG_RELEASE_SETTLE_NS),
                finish: PointerFinish::DragRelease,
            });
        } else {
            self.fail_pointer_inject(op, res, notices);
        }
    }

    fn complete_pointer_inject(
        &mut self,
        op: &PointerOp,
        now: u64,
        result: Inject,
        notices: &mut Notices,
    ) {
        if matches!(result, Inject::Done) {
            self.record_pointer_executed(op.block_seq, op.action_id, now, notices);
        } else {
            self.fail_pointer_inject(op, result, notices);
        }
    }

    fn fail_pointer_inject(&mut self, op: &PointerOp, result: Inject, notices: &mut Notices) {
        match result {
            Inject::Done => {}
            Inject::FocusChanged => {
                let mut first = Outcomes::default();
                first.add(
                    op.block_seq,
                    ActionOutcome::Uncertain(Uncertain {
                        id: op.action_id,
                        at_ns: clock::now_ns(),
                    }),
                );
                self.release_block(ReleaseReason::FocusLost, false, first, notices);
            }
            Inject::FocusLost => self.abort_pointer(op, ReleaseReason::FocusLost, false, notices),
            Inject::Blocked => {
                self.abort_pointer(op, ReleaseReason::InjectionBlocked, true, notices);
            }
        }
    }

    fn record_pointer_executed(
        &mut self,
        block_seq: u64,
        action_id: u64,
        now: u64,
        notices: &mut Notices,
    ) {
        if let Some(current) = self.current.as_mut() {
            current.executed.insert(action_id);
        }
        self.rate.push_back(now);
        let producer = self.current_producer();
        let mut out = Outcomes::default();
        out.add(
            block_seq,
            ActionOutcome::Executed(Executed {
                id: action_id,
                at_ns: clock::now_ns(),
            }),
        );
        out.emit(producer.as_ref(), notices);
    }

    fn abort_pointer(
        &mut self,
        op: &PointerOp,
        reason: ReleaseReason,
        revoke: bool,
        notices: &mut Notices,
    ) {
        let mut first = Outcomes::default();
        let outcome = if op.is_dragging() {
            ActionOutcome::Uncertain(Uncertain {
                id: op.action_id,
                at_ns: clock::now_ns(),
            })
        } else {
            ActionOutcome::Dropped(Dropped {
                id: op.action_id,
                reason: DropReason::Released,
            })
        };
        first.add(op.block_seq, outcome);
        self.release_block(reason, revoke, first, notices);
    }
}
