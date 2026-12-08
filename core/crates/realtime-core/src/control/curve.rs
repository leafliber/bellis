//! 最小急动度（minimum-jerk）绝对曲线与 100Hz 相对视角切片生成。

use std::collections::VecDeque;

pub(super) const MS: u64 = 1_000_000;
const STEP_NS: u64 = 10 * MS;
const MIN_GLIDE_DISTANCE_PX: f64 = 2.0;

#[derive(Clone, Copy, Debug)]
pub(super) enum WaypointStep {
    Abs { x: i32, y: i32 },
    Rel { dx: i32, dy: i32 },
}

#[derive(Clone, Copy, Debug)]
pub(super) struct Waypoint {
    pub(super) at_ns: u64,
    pub(super) step: WaypointStep,
}

#[derive(Clone, Copy)]
pub(super) struct CurveSpec {
    pub(super) start_ns: u64,
    pub(super) duration_ns: u64,
    pub(super) seed: u64,
    pub(super) arc_scale: f64,
    pub(super) max_arc_px: f64,
    pub(super) max_steps: u64,
}

pub(super) fn to_i32(value: u32) -> i32 {
    i32::try_from(value).unwrap_or(i32::MAX)
}

fn splitmix64(mut x: u64) -> u64 {
    x = x.wrapping_add(0x9E37_79B9_7F4A_7C15);
    x = (x ^ (x >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    x ^ (x >> 31)
}

pub(super) fn seed(action_id: u64, now: u64, from: (i32, i32), to: (i32, i32)) -> u64 {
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
pub(super) fn build_curve_waypoints(
    from: (i32, i32),
    to: (i32, i32),
    spec: CurveSpec,
) -> VecDeque<Waypoint> {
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
        out.push_back(Waypoint {
            at_ns,
            step: WaypointStep::Abs { x, y },
        });
    }
    out
}

pub(super) fn approach_path(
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

#[allow(
    clippy::cast_possible_truncation,
    clippy::cast_precision_loss,
    clippy::cast_sign_loss
)]
pub(super) fn build_relative_waypoints(
    dx: i32,
    dy: i32,
    now: u64,
) -> Option<(VecDeque<Waypoint>, u64)> {
    if dx == 0 && dy == 0 {
        return None;
    }
    let dist = f64::from(dx).hypot(f64::from(dy));
    let duration_ms = (75.0 + dist * 0.32).clamp(80.0, 380.0).round() as u64;
    let duration_ns = duration_ms.saturating_mul(MS);
    let steps = (duration_ns / STEP_NS).clamp(2, 38);
    let mut prev_x = 0_i32;
    let mut prev_y = 0_i32;
    let mut out = VecDeque::with_capacity(usize::try_from(steps).unwrap_or(40));

    for step in 1..=steps {
        let at_ns = now.saturating_add(duration_ns.saturating_mul(step) / steps);
        let (cum_x, cum_y) = if step == steps {
            (dx, dy)
        } else {
            let s = min_jerk((step as f64) / (steps as f64));
            (
                (f64::from(dx) * s).round() as i32,
                (f64::from(dy) * s).round() as i32,
            )
        };
        let step_dx = cum_x.saturating_sub(prev_x);
        let step_dy = cum_y.saturating_sub(prev_y);
        prev_x = cum_x;
        prev_y = cum_y;
        if step_dx != 0 || step_dy != 0 {
            out.push_back(Waypoint {
                at_ns,
                step: WaypointStep::Rel {
                    dx: step_dx,
                    dy: step_dy,
                },
            });
        }
    }
    (!out.is_empty()).then_some((out, now.saturating_add(duration_ns)))
}
