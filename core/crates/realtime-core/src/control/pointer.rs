//! 非阻塞拟真鼠标轨迹、平滑拖拽与 100Hz 相对视角转动状态机。

use std::collections::VecDeque;

use super::curve::{
    CurveSpec, MS, Waypoint, WaypointStep, approach_path, build_curve_waypoints,
    build_relative_waypoints, seed, to_i32,
};
use super::plan::{Outcomes, nanos};
use super::state::State;
use super::{Limits, Notices};
use crate::capture::FrameStatus;
use crate::clock;
use crate::input::{Inject, Momentary};
use crate::protocol::{
    ActionOutcome, Drag, DropReason, Dropped, Executed, MouseButton, MouseMove, ReleaseReason,
    Uncertain,
};

const HOVER_SETTLE_NS: u64 = 30 * MS;
const SCROLL_SETTLE_NS: u64 = 25 * MS;
const DRAG_PRESS_HOLD_NS: u64 = 70 * MS;
const DRAG_RELEASE_SETTLE_NS: u64 = 95 * MS;
const DRAG_SAFETY_MARGIN_NS: u64 = 500 * MS;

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
    RelativeDone,
}

#[derive(Debug)]
pub(super) struct PointerOp {
    pub(super) block_seq: u64,
    pub(super) action_id: u64,
    pub(super) base_frame: u64,
    pub(super) waypoints: VecDeque<Waypoint>,
    pub(super) finish_at_ns: u64,
    pub(super) finish: PointerFinish,
    pub(super) started_effect: bool,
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

    pub(super) fn is_relative(&self) -> bool {
        matches!(self.finish, PointerFinish::RelativeDone)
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
            started_effect: false,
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
            started_effect: false,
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
            started_effect: false,
        }
    }

    pub(super) fn relative_move(
        block_seq: u64,
        base_frame: u64,
        moved: &MouseMove,
        now: u64,
    ) -> Option<Self> {
        let (waypoints, finish_at_ns) = build_relative_waypoints(moved.dx, moved.dy, now)?;
        Some(Self {
            block_seq,
            action_id: moved.id,
            base_frame,
            waypoints,
            finish_at_ns,
            finish: PointerFinish::RelativeDone,
            started_effect: false,
        })
    }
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
                let res = match wp.step {
                    WaypointStep::Abs { x, y } => self.ledger.move_cursor(x, y),
                    WaypointStep::Rel { dx, dy } => self.ledger.move_relative(dx, dy),
                };
                match res {
                    Inject::Done => {
                        if matches!(wp.step, WaypointStep::Rel { .. }) {
                            op.started_effect = true;
                        }
                        self.pointer = Some(op);
                        continue;
                    }
                    Inject::FocusChanged if matches!(wp.step, WaypointStep::Rel { .. }) => {
                        op.started_effect = true;
                        self.abort_pointer(&op, ReleaseReason::FocusLost, false, notices);
                        return;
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
        if !op.is_dragging() && !op.is_relative() && frames.geometry_changed_since(op.base_frame) {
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
            PointerFinish::RelativeDone => {
                self.record_pointer_executed(op.block_seq, op.action_id, now, notices);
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
                started_effect: true,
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
        let outcome = if op.is_dragging() || op.started_effect {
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
