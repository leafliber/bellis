//! 控制状态单元测试：三方权威、心跳超时、动作块调度/去重/限速/最长按住、统一许可续约/吊销/急停与释放。

use std::sync::Arc;
use std::time::Duration;

use crate::capture::{FrameStatus, Geometry};
use crate::control::{Configured, Control, Limits, Notice, Notices, Rejection, check_block};
use crate::input::ledger::tests::{Recorder, axis, key};
use crate::protocol::{
    Action, ActionBlock, ActionOutcome, ActionSubmitResult, Click, ControlStep, Drag, DropReason,
    InputPolicy, KeyPress, LatestFrame, LeaseRenewParams, LeaseStatus, MouseButton, MouseMove,
    NormRect, Producer, ProducerHeartbeatParams, RejectReason, ReleaseReason,
};

const MS: u64 = 1_000_000;
const T0: u64 = 1_000_000 * MS;

fn limits() -> Limits {
    Limits {
        heartbeat_timeout: Duration::from_millis(500),
        max_frame_age: Duration::from_millis(100),
    }
}

fn producer(id: &str, generation: u64) -> Producer {
    Producer {
        id: id.to_owned(),
        generation,
    }
}

fn beat(id: &str, generation: u64, seq: u64) -> ProducerHeartbeatParams {
    ProducerHeartbeatParams {
        producer: producer(id, generation),
        seq,
    }
}

fn fresh_frames(capture_ns: u64) -> Arc<FrameStatus> {
    let frames = Arc::new(FrameStatus::default());
    frames.record(
        LatestFrame {
            frame_number: 1,
            capture_ns,
        },
        Geometry {
            width: 100,
            height: 100,
            dpi: 96,
        },
        None,
    );
    frames
}

fn block(seq: u64, start: u64, valid_ms: u64, steps: Vec<ControlStep>) -> ActionBlock {
    ActionBlock {
        producer: producer("a", 1),
        seq,
        base_frame: 1,
        start_ns: start,
        deadline_ns: start + valid_ms * MS,
        steps,
    }
}

fn receipts(notices: &Notices) -> Vec<(u64, Vec<String>)> {
    notices
        .receipts()
        .into_iter()
        .map(|receipt| {
            let outcomes = receipt
                .outcomes
                .iter()
                .map(|o| match o {
                    ActionOutcome::Executed(e) => format!("executed {}", e.id),
                    ActionOutcome::Dropped(d) => format!("dropped {} {:?}", d.id, d.reason),
                    ActionOutcome::Uncertain(u) => format!("uncertain {}", u.id),
                })
                .collect();
            (receipt.block_seq, outcomes)
        })
        .collect()
}

#[test]
fn three_way_authority_blocks_without_lease_heartbeat_or_fresh_frame() {
    let frames = fresh_frames(T0);
    let recorder = Recorder::default();
    let control = Control::new(limits(), Arc::clone(&frames), recorder.backend(), false);

    // 1. 缺许可：心跳新鲜、帧新鲜 -> 释放 NoLease。
    control.heartbeat(&beat("a", 1, 1), T0).unwrap();
    let blk = block(
        1,
        T0,
        200,
        vec![ControlStep {
            offset_ns: 0,
            held: vec![key(0x11)],
            actions: vec![],
        }],
    );
    assert!(matches!(
        control.submit(blk, T0).0,
        ActionSubmitResult::Accepted(_)
    ));
    assert_eq!(control.tick(T0).released(), [ReleaseReason::NoLease]);
    assert_eq!(recorder.take(), ["release all NoLease"]);

    // 2. 授予许可但帧已过期（超过 100ms）：释放 FrameStale。
    let (res, _) = control.grant_lease(
        &LeaseRenewParams {
            token: 1,
            expires_ns: T0 + 2000 * MS,
        },
        || T0 + 200 * MS,
    );
    assert!(res.is_ok());
    control.heartbeat(&beat("a", 1, 2), T0 + 200 * MS).unwrap();
    let blk2 = block(
        2,
        T0 + 200 * MS,
        200,
        vec![ControlStep {
            offset_ns: 0,
            held: vec![key(0x11)],
            actions: vec![],
        }],
    );
    assert!(matches!(
        control.submit(blk2, T0 + 200 * MS).0,
        ActionSubmitResult::Accepted(_)
    ));
    assert_eq!(
        control.tick(T0 + 200 * MS).released(),
        [ReleaseReason::FrameStale]
    );

    // 3. 帧新鲜 + 心跳新鲜 + 许可有效 -> 成功按下并在心跳超时时自动释放！
    frames.record(
        LatestFrame {
            frame_number: 2,
            capture_ns: T0 + 250 * MS,
        },
        Geometry {
            width: 100,
            height: 100,
            dpi: 96,
        },
        None,
    );
    let blk3 = block(
        3,
        T0 + 250 * MS,
        900,
        vec![ControlStep {
            offset_ns: 0,
            held: vec![key(0x11)],
            actions: vec![],
        }],
    );
    assert!(matches!(
        control.submit(blk3, T0 + 250 * MS).0,
        ActionSubmitResult::Accepted(_)
    ));
    assert!(control.tick(T0 + 250 * MS).is_empty());
    assert_eq!(recorder.take(), ["release all FrameStale", "down key 0x11"]);

    // 500ms 后心跳超时 -> Fail-Closed 释放。
    assert_eq!(
        control.tick(T0 + 700 * MS).released(),
        [ReleaseReason::HeartbeatTimeout]
    );
    assert_eq!(
        recorder.take(),
        ["up key 0x11", "release all HeartbeatTimeout"]
    );
}

#[test]
#[allow(clippy::too_many_lines, reason = "端到端覆盖全部输入策略分支")]
fn policy_enforces_whitelist_regions_rate_momentary_and_max_hold() {
    let frames = fresh_frames(T0);
    let recorder = Recorder::default();
    let control = Control::new(limits(), Arc::clone(&frames), recorder.backend(), true);
    let policy = InputPolicy {
        click_buttons: vec![MouseButton::Left],
        press_keys: vec![0x1C],
        scroll: false,
        drag: false,
        click_regions: vec![NormRect {
            left: 0.0,
            top: 0.0,
            right: 0.5,
            bottom: 0.5,
        }],
        forbidden_zones: vec![NormRect {
            left: 0.2,
            top: 0.2,
            right: 0.3,
            bottom: 0.3,
        }],
        press_duration_ms: 40,
        max_rate: 1.0,
        hold_keys: vec![0x11],
        hold_buttons: vec![],
        max_hold_ms: Some(200),
        relative_move: false,
        max_relative_delta: None,
    };
    assert_eq!(control.configure(&policy).unwrap(), Configured::Accepted);
    assert_eq!(control.configure(&policy).unwrap(), Configured::Conflict);
    control
        .grant_lease(
            &LeaseRenewParams {
                token: 1,
                expires_ns: T0 + 2000 * MS,
            },
            || T0,
        )
        .0
        .unwrap();
    control.heartbeat(&beat("a", 1, 1), T0).unwrap();

    // 不在白名单的键被整块拒绝。
    let bad = block(
        1,
        T0,
        300,
        vec![ControlStep {
            offset_ns: 0,
            held: vec![],
            actions: vec![Action::KeyPress(KeyPress {
                id: 1,
                scan_code: 0x99,
            })],
        }],
    );
    assert!(matches!(
        control.submit(bad, T0).0,
        ActionSubmitResult::Rejected(r) if r.reason == RejectReason::NotAllowed
    ));

    // 点击禁区被丢弃，点击允许区按瞬时按住 40ms 后抬起，第二下触发限速，持续按住超 200ms 触发 MaxHold。
    let ok = block(
        2,
        T0,
        400,
        vec![ControlStep {
            offset_ns: 0,
            held: vec![key(0x11)],
            actions: vec![
                Action::Click(Click {
                    id: 10,
                    x: 25,
                    y: 25,
                    button: MouseButton::Left,
                }),
                Action::Click(Click {
                    id: 11,
                    x: 10,
                    y: 10,
                    button: MouseButton::Left,
                }),
                Action::Click(Click {
                    id: 12,
                    x: 10,
                    y: 10,
                    button: MouseButton::Left,
                }),
            ],
        }],
    );
    assert!(matches!(
        control.submit(ok, T0).0,
        ActionSubmitResult::Accepted(_)
    ));
    let _ = control.tick(T0);
    // 40ms 后瞬时抬起，接着第 3 个点击因限速被丢弃。
    let notices = control.tick(T0 + 40 * MS);
    assert_eq!(
        receipts(&notices),
        vec![(
            2,
            vec![
                "dropped 10 NotAllowed".into(),
                "executed 11".into(),
                "dropped 12 RateLimited".into(),
            ]
        )]
    );
    // 200ms 后触发 MaxHold 释放全部持续按住。
    frames.record(
        LatestFrame {
            frame_number: 2,
            capture_ns: T0 + 180 * MS,
        },
        Geometry {
            width: 100,
            height: 100,
            dpi: 96,
        },
        None,
    );
    let max_hold = control.tick(T0 + 200 * MS);
    assert_eq!(max_hold.released(), [ReleaseReason::MaxHold]);
}

#[test]
fn input_stop_and_release_do_not_block_on_capture_lock() {
    let frames = fresh_frames(T0);
    let recorder = Recorder::default();
    let control = Control::new(limits(), Arc::clone(&frames), recorder.backend(), false);
    let now = crate::clock::now_ns();
    control
        .grant_lease(
            &LeaseRenewParams {
                token: 5,
                expires_ns: now + 10_000 * MS,
            },
            || now,
        )
        .0
        .unwrap();

    // 旧水位停止不触碰更新的有效令牌 5。
    let (id, notices) = control.stop_input(Some(4), || now + MS);
    assert_eq!(id, None);
    assert!(notices.is_empty());
    assert_eq!(control.health().lease, LeaseStatus::Valid);

    // 占住采集锁期间，无条件 input.stop 仍能立即释放，绝不死锁。
    let _guard = frames.hold();
    let (id, notices) = control.stop_input(None, || now + 2 * MS);
    assert!(id.is_some());
    assert_eq!(notices.released(), [ReleaseReason::InputStop]);
    assert!(matches!(
        notices.0.first(),
        Some(Notice::Released(r)) if r.token == Some(5)
    ));
}

#[test]
fn check_block_and_heartbeat_rejections() {
    let bad = block(
        1,
        T0,
        100,
        vec![ControlStep {
            offset_ns: 0,
            held: vec![axis("yaw", 2.0)],
            actions: vec![],
        }],
    );
    assert!(check_block(&bad).is_err());

    let control = Control::new(limits(), fresh_frames(T0), None, false);
    assert!(control.heartbeat(&beat("a", 2, 1), T0).is_ok());
    assert_eq!(
        control.heartbeat(&beat("a", 1, 1), T0).unwrap_err(),
        Rejection::StaleGeneration
    );
    assert_eq!(
        control.heartbeat(&beat("b", 2, 1), T0).unwrap_err(),
        Rejection::ProducerMismatch
    );
    assert_eq!(
        control.heartbeat(&beat("a", 2, 1), T0).unwrap_err(),
        Rejection::StaleSeq
    );
    let _ = DropReason::Duplicate;
}

#[derive(Clone)]
struct CursorRecorder {
    pos: Arc<std::sync::Mutex<(i32, i32)>>,
    log: Arc<std::sync::Mutex<Vec<String>>>,
}

impl CursorRecorder {
    fn new(start: (i32, i32)) -> Self {
        Self {
            pos: Arc::new(std::sync::Mutex::new(start)),
            log: Arc::new(std::sync::Mutex::new(Vec::new())),
        }
    }

    fn take(&self) -> Vec<String> {
        std::mem::take(&mut *self.log.lock().unwrap())
    }
}

impl crate::input::InputBackend for CursorRecorder {
    fn press(&mut self, _input: &crate::protocol::HeldInput) -> crate::input::Inject {
        crate::input::Inject::Done
    }

    fn release(&mut self, _input: &crate::protocol::HeldInput) -> bool {
        true
    }

    fn act(&mut self, _action: &Action) -> crate::input::Inject {
        crate::input::Inject::Done
    }

    fn begin_momentary(&mut self, momentary: &crate::input::Momentary) -> crate::input::Inject {
        self.log
            .lock()
            .unwrap()
            .push(format!("begin {momentary:?}"));
        crate::input::Inject::Done
    }

    fn end_momentary(&mut self, momentary: &crate::input::Momentary) -> bool {
        self.log.lock().unwrap().push(format!("end {momentary:?}"));
        true
    }

    fn released_all(&mut self, reason: ReleaseReason, _release_id: u64) {
        self.log.lock().unwrap().push(format!("release {reason:?}"));
    }

    fn cursor_client_pos(&self) -> Option<(i32, i32)> {
        Some(*self.pos.lock().unwrap())
    }

    fn move_cursor(&mut self, x: i32, y: i32) -> crate::input::Inject {
        *self.pos.lock().unwrap() = (x, y);
        self.log.lock().unwrap().push(format!("move {x},{y}"));
        crate::input::Inject::Done
    }

    fn move_relative(&mut self, dx: i32, dy: i32) -> crate::input::Inject {
        let mut p = self.pos.lock().unwrap();
        *p = (p.0 + dx, p.1 + dy);
        self.log.lock().unwrap().push(format!("rel {dx},{dy}"));
        crate::input::Inject::Done
    }

    fn scroll_here(&mut self, notches: i32) -> crate::input::Inject {
        self.log.lock().unwrap().push(format!("scroll {notches}"));
        crate::input::Inject::Done
    }
}

fn pointer_test_harness(start: (i32, i32)) -> (Arc<FrameStatus>, CursorRecorder, Control) {
    let frames = Arc::new(FrameStatus::default());
    frames.record(
        LatestFrame {
            frame_number: 1,
            capture_ns: T0,
        },
        Geometry {
            width: 1000,
            height: 1000,
            dpi: 96,
        },
        None,
    );
    let rec = CursorRecorder::new(start);
    let control = Control::new(
        Limits {
            heartbeat_timeout: Duration::from_millis(2000),
            max_frame_age: Duration::from_millis(500),
        },
        Arc::clone(&frames),
        Some(Box::new(rec.clone())),
        true,
    );
    let policy = InputPolicy {
        click_buttons: vec![MouseButton::Left],
        press_keys: vec![],
        scroll: true,
        drag: true,
        click_regions: vec![NormRect {
            left: 0.0,
            top: 0.0,
            right: 1.0,
            bottom: 1.0,
        }],
        forbidden_zones: vec![NormRect {
            left: 0.9,
            top: 0.9,
            right: 1.0,
            bottom: 1.0,
        }],
        press_duration_ms: 40,
        max_rate: 10.0,
        hold_keys: vec![],
        hold_buttons: vec![],
        max_hold_ms: None,
        relative_move: true,
        max_relative_delta: Some(850),
    };
    assert_eq!(control.configure(&policy).unwrap(), Configured::Accepted);
    control
        .grant_lease(
            &LeaseRenewParams {
                token: 1,
                expires_ns: T0 + 10_000 * MS,
            },
            || T0,
        )
        .0
        .unwrap();
    control.heartbeat(&beat("a", 1, 1), T0).unwrap();
    (frames, rec, control)
}

fn record_pointer_frame(frames: &FrameStatus, n: u64, ts: u64) {
    frames.record(
        LatestFrame {
            frame_number: n,
            capture_ns: ts,
        },
        Geometry {
            width: 1000,
            height: 1000,
            dpi: 96,
        },
        None,
    );
}

#[test]
fn smooth_pointer_glides_before_click() {
    let (frames, rec, control) = pointer_test_harness((50, 50));
    let click_blk = block(
        1,
        T0,
        1500,
        vec![ControlStep {
            offset_ns: 0,
            held: vec![],
            actions: vec![Action::Click(Click {
                id: 1,
                x: 450,
                y: 350,
                button: MouseButton::Left,
            })],
        }],
    );
    assert!(matches!(
        control.submit(click_blk, T0).0,
        ActionSubmitResult::Accepted(_)
    ));
    let mut click_receipt = Vec::new();
    for step in 0..=40 {
        let t = T0 + step * 10 * MS;
        record_pointer_frame(&frames, 1 + step, t);
        click_receipt.extend(receipts(&control.tick(t)));
    }
    assert_eq!(click_receipt, vec![(1, vec!["executed 1".to_owned()])]);
    let events = rec.take();
    let moves: Vec<&String> = events.iter().filter(|e| e.starts_with("move ")).collect();
    assert!(
        moves.len() >= 10,
        "expected smooth waypoints, got {events:?}"
    );
    assert_eq!(moves.last().unwrap().as_str(), "move 450,350");
    let first_click_idx = events.iter().position(|e| e.starts_with("begin ")).unwrap();
    let last_move_idx = events.iter().rposition(|e| e.starts_with("move ")).unwrap();
    assert!(last_move_idx < first_click_idx);
}

#[test]
fn smooth_drag_validates_policy_and_releases_fail_closed() {
    let (frames, rec, control) = pointer_test_harness((450, 350));
    let bad_drag = block(
        1,
        T0,
        1500,
        vec![ControlStep {
            offset_ns: 0,
            held: vec![],
            actions: vec![Action::Drag(Drag {
                id: 1,
                from_x: 100,
                from_y: 100,
                to_x: 950,
                to_y: 950,
                button: MouseButton::Left,
                duration_ms: 200,
            })],
        }],
    );
    assert!(matches!(
        control.submit(bad_drag, T0).0,
        ActionSubmitResult::Accepted(_)
    ));
    assert_eq!(
        receipts(&control.tick(T0)),
        vec![(1, vec!["dropped 1 NotAllowed".to_owned()])]
    );

    let t1 = T0 + 50 * MS;
    record_pointer_frame(&frames, 2, t1);
    let drag_blk = block(
        2,
        t1,
        2000,
        vec![ControlStep {
            offset_ns: 0,
            held: vec![],
            actions: vec![Action::Drag(Drag {
                id: 2,
                from_x: 450,
                from_y: 350,
                to_x: 700,
                to_y: 360,
                button: MouseButton::Left,
                duration_ms: 200,
            })],
        }],
    );
    assert!(matches!(
        control.submit(drag_blk, t1).0,
        ActionSubmitResult::Accepted(_)
    ));
    let mut drag_receipt = Vec::new();
    for step in 0..=40 {
        let t = t1 + step * 10 * MS;
        record_pointer_frame(&frames, 3 + step, t);
        drag_receipt.extend(receipts(&control.tick(t)));
    }
    assert_eq!(drag_receipt, vec![(2, vec!["executed 2".to_owned()])]);
    let drag_events = rec.take();
    let press_idx = drag_events
        .iter()
        .position(|e| e.starts_with("begin "))
        .unwrap();
    let end_idx = drag_events
        .iter()
        .position(|e| e.starts_with("end "))
        .unwrap();
    let mid_moves = drag_events[press_idx + 1..end_idx]
        .iter()
        .filter(|e| e.starts_with("move "))
        .count();
    assert!(
        mid_moves >= 10,
        "expected smooth drag moves, got {drag_events:?}"
    );
    assert_eq!(drag_events[end_idx - 1].as_str(), "move 700,360");
}

#[test]
fn smooth_drag_takeover_releases_fail_closed() {
    let (frames, rec, control) = pointer_test_harness((700, 360));
    let mid_blk = block(
        1,
        T0,
        2000,
        vec![ControlStep {
            offset_ns: 0,
            held: vec![],
            actions: vec![Action::Drag(Drag {
                id: 1,
                from_x: 700,
                from_y: 360,
                to_x: 200,
                to_y: 360,
                button: MouseButton::Left,
                duration_ms: 300,
            })],
        }],
    );
    assert!(matches!(
        control.submit(mid_blk, T0).0,
        ActionSubmitResult::Accepted(_)
    ));
    let _ = control.tick(T0);
    record_pointer_frame(&frames, 2, T0 + 50 * MS);
    let _ = control.tick(T0 + 50 * MS);
    let stop_notices = control.local_revoke(ReleaseReason::Takeover);
    assert_eq!(stop_notices.released(), [ReleaseReason::Takeover]);
    assert_eq!(
        receipts(&stop_notices),
        vec![(1, vec!["uncertain 1".to_owned()])]
    );
    assert!(rec.take().iter().any(|e| e.starts_with("end ")));
}

#[test]
fn smooth_drag_enforces_press_hold_and_release_settle_dwell() {
    let (frames, rec, control) = pointer_test_harness((400, 400));
    let drag_blk = block(
        1,
        T0,
        2000,
        vec![ControlStep {
            offset_ns: 0,
            held: vec![],
            actions: vec![Action::Drag(Drag {
                id: 1,
                from_x: 400,
                from_y: 400,
                to_x: 700,
                to_y: 400,
                button: MouseButton::Left,
                duration_ms: 200,
            })],
        }],
    );
    assert!(matches!(
        control.submit(drag_blk, T0).0,
        ActionSubmitResult::Accepted(_)
    ));
    // T0 presses MouseDown; during the 70ms press-hold dwell no drag move fires yet.
    let _ = control.tick(T0);
    assert!(rec.take().iter().any(|e| e.starts_with("begin ")));
    record_pointer_frame(&frames, 2, T0 + 50 * MS);
    let _ = control.tick(T0 + 50 * MS);
    assert!(
        rec.take().is_empty(),
        "expected press-hold dwell before moving"
    );

    // Finish moving by T0 + 270ms; release must NOT happen until after 95ms settle (T0 + 365ms).
    let mut executed = Vec::new();
    for step in 6..=32 {
        let t = T0 + step * 10 * MS;
        record_pointer_frame(&frames, 2 + step, t);
        executed.extend(receipts(&control.tick(t)));
    }
    assert!(
        executed.is_empty(),
        "expected release settle dwell before lifting"
    );
    let moves = rec.take();
    assert_eq!(moves.last().map(String::as_str), Some("move 700,400"));

    record_pointer_frame(&frames, 40, T0 + 370 * MS);
    executed.extend(receipts(&control.tick(T0 + 370 * MS)));
    assert_eq!(executed, vec![(1, vec!["executed 1".to_owned()])]);
    assert!(rec.take().iter().any(|e| e.starts_with("end ")));
}

#[test]
fn relative_camera_turn_slices_at_100hz_with_exact_displacement() {
    let (frames, rec, control) = pointer_test_harness((500, 500));
    let turn_blk = ActionBlock {
        producer: producer("a", 1),
        seq: 1,
        base_frame: 1,
        start_ns: T0,
        deadline_ns: T0 + 1500 * MS,
        steps: vec![ControlStep {
            offset_ns: 0,
            held: vec![],
            actions: vec![Action::MouseMove(MouseMove {
                id: 9,
                dx: 240,
                dy: -30,
            })],
        }],
    };
    assert!(matches!(
        control.submit(turn_blk, T0).0,
        ActionSubmitResult::Accepted(_)
    ));
    let mut executed = Vec::new();
    for step in 0..=25 {
        let t = T0 + step * 10 * MS;
        record_pointer_frame(&frames, 2 + step, t);
        executed.extend(receipts(&control.tick(t)));
    }
    assert_eq!(executed, vec![(1, vec!["executed 9".to_owned()])]);
    let rels = rec.take();
    assert!(rels.len() >= 6 && rels.iter().all(|s| s.starts_with("rel ")));
    assert_eq!(*rec.pos.lock().unwrap(), (500 + 240, 500 - 30));
}
