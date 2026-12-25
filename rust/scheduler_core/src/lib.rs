use std::slice;
use std::time::{Duration, Instant};

fn free_intervals(occupied: &mut Vec<(i32, i32)>, windows: &[(i32, i32)]) -> Vec<(i32, i32)> {
    occupied.sort_unstable();
    let mut free = Vec::new();
    for &(window_start, window_end) in windows {
        let mut cursor = window_start;
        for &(occupied_start, occupied_end) in occupied.iter() {
            if occupied_end <= cursor {
                continue;
            }
            if occupied_start >= window_end {
                break;
            }
            if occupied_start > cursor {
                free.push((cursor, occupied_start.min(window_end)));
            }
            cursor = cursor.max(occupied_end);
            if cursor >= window_end {
                break;
            }
        }
        if cursor < window_end {
            free.push((cursor, window_end));
        }
    }

    let mut merged: Vec<(i32, i32)> = Vec::with_capacity(free.len());
    for (start, end) in free {
        if let Some(last) = merged.last_mut() {
            if last.1 >= start {
                last.1 = last.1.max(end);
                continue;
            }
        }
        merged.push((start, end));
    }
    merged
}

/// Find the first day able to hold an order and write its fragments to the output arrays.
///
/// Returns 1 when found, 0 when no day is feasible, and -1 for invalid arguments.
#[no_mangle]
pub unsafe extern "C" fn scheduler_find_slot(
    day_count: usize,
    occupied_count: usize,
    occupied_days: *const i32,
    occupied_starts: *const i32,
    occupied_ends: *const i32,
    day_loads: *const i32,
    window_count: usize,
    window_starts: *const i32,
    window_ends: *const i32,
    order_seconds: i32,
    quota_limit: i32,
    preferred_start: i32,
    out_day: *mut i32,
    out_count: *mut usize,
    out_starts: *mut i32,
    out_ends: *mut i32,
    out_capacity: usize,
) -> i32 {
    if day_count == 0
        || window_count == 0
        || order_seconds < 0
        || occupied_days.is_null()
        || occupied_starts.is_null()
        || occupied_ends.is_null()
        || day_loads.is_null()
        || window_starts.is_null()
        || window_ends.is_null()
        || out_day.is_null()
        || out_count.is_null()
        || out_starts.is_null()
        || out_ends.is_null()
    {
        return -1;
    }

    let occ_days = slice::from_raw_parts(occupied_days, occupied_count);
    let occ_starts = slice::from_raw_parts(occupied_starts, occupied_count);
    let occ_ends = slice::from_raw_parts(occupied_ends, occupied_count);
    let loads = slice::from_raw_parts(day_loads, day_count);
    let starts = slice::from_raw_parts(window_starts, window_count);
    let ends = slice::from_raw_parts(window_ends, window_count);
    let windows: Vec<(i32, i32)> = starts.iter().copied().zip(ends.iter().copied()).collect();

    for day in 0..day_count {
        if quota_limit >= 0 && loads[day].saturating_add(order_seconds) > quota_limit {
            continue;
        }
        let mut occupied = Vec::new();
        for index in 0..occupied_count {
            if occ_days[index] == day as i32 {
                occupied.push((occ_starts[index], occ_ends[index]));
            }
        }
        let free = free_intervals(&mut occupied, &windows);
        let mut fragments = Vec::new();
        let mut remaining = order_seconds;
        for (start, end) in free {
            if remaining <= 0 {
                break;
            }
            let begin = if preferred_start >= 0 {
                preferred_start.max(start)
            } else {
                start
            };
            let span = end - begin;
            if span <= 0 {
                continue;
            }
            let take = span.min(remaining);
            fragments.push((begin, begin + take));
            remaining -= take;
        }
        if remaining > 0 {
            continue;
        }
        if fragments.is_empty() {
            let anchor = if preferred_start >= 0 {
                preferred_start
            } else {
                windows[0].0
            };
            fragments.push((anchor, anchor));
        }
        if preferred_start >= 0 && fragments[0].0 != preferred_start {
            continue;
        }
        if fragments.len() > out_capacity {
            return -1;
        }
        *out_day = day as i32;
        *out_count = fragments.len();
        for (index, (start, end)) in fragments.into_iter().enumerate() {
            *out_starts.add(index) = start;
            *out_ends.add(index) = end;
        }
        return 1;
    }
    *out_count = 0;
    0
}

#[derive(Clone, Debug, PartialEq)]
struct Slot {
    day: i32,
    fragments: Vec<(i32, i32)>,
}

#[derive(Clone, Debug, PartialEq)]
struct ChainStep {
    preempted_by: usize,
    moved: usize,
    old_slot: Slot,
    new_slot: Slot,
}

struct ChainSearch<'a> {
    day_count: usize,
    seconds: &'a [i32],
    quota_limits: &'a [i32],
    preferred_starts: &'a [i32],
    reworkable: &'a [u8],
    priority_ranks: &'a [i32],
    allowed_days: &'a [u8],
    window_offsets: &'a [usize],
    window_starts: &'a [i32],
    window_ends: &'a [i32],
    slots: Vec<Option<Slot>>,
    max_branches: usize,
    max_depth: usize,
    deadline: Option<Instant>,
    visited: usize,
    exhausted: bool,
    steps: Vec<ChainStep>,
}

impl ChainSearch<'_> {
    fn windows(&self, order: usize) -> Vec<(i32, i32)> {
        let start = self.window_offsets[order];
        let end = self.window_offsets[order + 1];
        self.window_starts[start..end]
            .iter()
            .copied()
            .zip(self.window_ends[start..end].iter().copied())
            .collect()
    }

    fn find_slot(&self, order: usize) -> Option<Slot> {
        let windows = self.windows(order);
        for day in 0..self.day_count {
            if self.allowed_days[order * self.day_count + day] == 0 {
                continue;
            }
            let load = self
                .slots
                .iter()
                .enumerate()
                .filter_map(|(index, slot)| {
                    slot.as_ref()
                        .filter(|slot| slot.day == day as i32)
                        .map(|_| self.seconds[index])
                })
                .sum::<i32>();
            let quota = self.quota_limits[order];
            if quota >= 0 && load.saturating_add(self.seconds[order]) > quota {
                continue;
            }
            let mut occupied = self
                .slots
                .iter()
                .filter_map(|slot| slot.as_ref())
                .filter(|slot| slot.day == day as i32)
                .flat_map(|slot| slot.fragments.iter().copied())
                .collect::<Vec<_>>();
            let free = free_intervals(&mut occupied, &windows);
            let mut fragments = Vec::new();
            let mut remaining = self.seconds[order];
            for (start, end) in free {
                if remaining <= 0 {
                    break;
                }
                let preferred = self.preferred_starts[order];
                let begin = if preferred >= 0 {
                    preferred.max(start)
                } else {
                    start
                };
                let span = end - begin;
                if span <= 0 {
                    continue;
                }
                let take = span.min(remaining);
                fragments.push((begin, begin + take));
                remaining -= take;
            }
            if remaining > 0 {
                continue;
            }
            if fragments.is_empty() {
                let preferred = self.preferred_starts[order];
                let anchor = if preferred >= 0 {
                    preferred
                } else {
                    windows[0].0
                };
                fragments.push((anchor, anchor));
            }
            if self.preferred_starts[order] >= 0 && fragments[0].0 != self.preferred_starts[order] {
                continue;
            }
            return Some(Slot {
                day: day as i32,
                fragments,
            });
        }
        None
    }

    fn take_branch(&mut self, depth: usize) -> bool {
        if depth > self.max_depth
            || self.visited >= self.max_branches
            || self
                .deadline
                .is_some_and(|deadline| Instant::now() >= deadline)
        {
            self.exhausted = true;
            return false;
        }
        self.visited += 1;
        true
    }

    fn try_place(&mut self, order: usize, banned: &[bool], depth: usize) -> bool {
        if let Some(slot) = self.find_slot(order) {
            self.slots[order] = Some(slot);
            return true;
        }

        for day in 0..self.day_count {
            if self.allowed_days[order * self.day_count + day] == 0 {
                continue;
            }
            let mut candidates = self
                .slots
                .iter()
                .enumerate()
                .filter_map(|(index, slot)| {
                    slot.as_ref()
                        .filter(|slot| {
                            slot.day == day as i32
                                && self.reworkable[index] != 0
                                && !banned[index]
                                && index != order
                        })
                        .map(|_| index)
                })
                .collect::<Vec<_>>();
            candidates.sort_by_key(|index| self.priority_ranks[*index]);

            for occupant in candidates {
                if !self.take_branch(depth + 1) {
                    return false;
                }
                let snapshot = self.slots.clone();
                let steps_len = self.steps.len();
                let old_slot = self.slots[occupant].clone().expect("candidate has slot");
                self.slots[occupant] = None;

                let Some(new_order_slot) = self.find_slot(order) else {
                    self.slots = snapshot;
                    self.steps.truncate(steps_len);
                    continue;
                };
                self.slots[order] = Some(new_order_slot);

                let mut next_banned = banned.to_vec();
                next_banned[occupant] = true;
                if !self.try_place(occupant, &next_banned, depth + 1) {
                    self.slots = snapshot;
                    self.steps.truncate(steps_len);
                    if self.exhausted {
                        return false;
                    }
                    continue;
                }

                let new_slot = self.slots[occupant].clone().expect("moved order has slot");
                self.steps.push(ChainStep {
                    preempted_by: order,
                    moved: occupant,
                    old_slot,
                    new_slot,
                });
                return true;
            }
        }
        false
    }
}

/// Execute the complete recursive chain-rework search for one airport.
///
/// Returns 1 when the target is placed, 0 when no solution is found, and -1 for
/// invalid arguments or insufficient output capacity. On a 0 return the caller's
/// calendar must remain unchanged.
#[no_mangle]
pub unsafe extern "C" fn scheduler_chain_search(
    order_count: usize,
    day_count: usize,
    seconds: *const i32,
    quota_limits: *const i32,
    preferred_starts: *const i32,
    reworkable: *const u8,
    priority_ranks: *const i32,
    allowed_days: *const u8,
    window_offsets: *const usize,
    window_starts: *const i32,
    window_ends: *const i32,
    window_count: usize,
    initial_slot_days: *const i32,
    initial_fragment_offsets: *const usize,
    initial_fragment_starts: *const i32,
    initial_fragment_ends: *const i32,
    initial_fragment_count: usize,
    target_order: usize,
    max_branches: usize,
    max_depth: usize,
    max_millis: u64,
    out_slot_days: *mut i32,
    out_fragment_offsets: *mut usize,
    out_fragment_starts: *mut i32,
    out_fragment_ends: *mut i32,
    out_fragment_capacity: usize,
    out_step_count: *mut usize,
    out_step_preempted_by: *mut usize,
    out_step_moved: *mut usize,
    out_step_old_day: *mut i32,
    out_step_old_start: *mut i32,
    out_step_old_end: *mut i32,
    out_step_new_day: *mut i32,
    out_step_new_start: *mut i32,
    out_step_new_end: *mut i32,
    out_step_capacity: usize,
    out_visited: *mut usize,
    out_exhausted: *mut u8,
) -> i32 {
    if order_count == 0
        || day_count == 0
        || target_order >= order_count
        || max_branches == 0
        || max_depth == 0
        || seconds.is_null()
        || quota_limits.is_null()
        || preferred_starts.is_null()
        || reworkable.is_null()
        || priority_ranks.is_null()
        || allowed_days.is_null()
        || window_offsets.is_null()
        || window_starts.is_null()
        || window_ends.is_null()
        || initial_slot_days.is_null()
        || initial_fragment_offsets.is_null()
        || initial_fragment_starts.is_null()
        || initial_fragment_ends.is_null()
        || out_slot_days.is_null()
        || out_fragment_offsets.is_null()
        || out_fragment_starts.is_null()
        || out_fragment_ends.is_null()
        || out_step_count.is_null()
        || out_step_preempted_by.is_null()
        || out_step_moved.is_null()
        || out_step_old_day.is_null()
        || out_step_old_start.is_null()
        || out_step_old_end.is_null()
        || out_step_new_day.is_null()
        || out_step_new_start.is_null()
        || out_step_new_end.is_null()
        || out_visited.is_null()
        || out_exhausted.is_null()
    {
        return -1;
    }

    let seconds = slice::from_raw_parts(seconds, order_count);
    let quotas = slice::from_raw_parts(quota_limits, order_count);
    let preferred = slice::from_raw_parts(preferred_starts, order_count);
    let reworkable = slice::from_raw_parts(reworkable, order_count);
    let ranks = slice::from_raw_parts(priority_ranks, order_count);
    let allowed = slice::from_raw_parts(allowed_days, order_count * day_count);
    let window_offsets = slice::from_raw_parts(window_offsets, order_count + 1);
    let window_starts = slice::from_raw_parts(window_starts, window_count);
    let window_ends = slice::from_raw_parts(window_ends, window_count);
    let slot_days = slice::from_raw_parts(initial_slot_days, order_count);
    let fragment_offsets = slice::from_raw_parts(initial_fragment_offsets, order_count + 1);
    let fragment_starts = slice::from_raw_parts(initial_fragment_starts, initial_fragment_count);
    let fragment_ends = slice::from_raw_parts(initial_fragment_ends, initial_fragment_count);

    if window_offsets[order_count] != window_count
        || fragment_offsets[order_count] != initial_fragment_count
        || (0..order_count).any(|index| {
            window_offsets[index] > window_offsets[index + 1]
                || window_offsets[index + 1] > window_count
                || window_offsets[index] == window_offsets[index + 1]
                || fragment_offsets[index] > fragment_offsets[index + 1]
                || fragment_offsets[index + 1] > initial_fragment_count
                || seconds[index] < 0
        })
    {
        return -1;
    }

    let mut slots = Vec::with_capacity(order_count);
    for index in 0..order_count {
        if slot_days[index] < 0 {
            slots.push(None);
            continue;
        }
        let start = fragment_offsets[index];
        let end = fragment_offsets[index + 1];
        if start == end {
            return -1;
        }
        slots.push(Some(Slot {
            day: slot_days[index],
            fragments: fragment_starts[start..end]
                .iter()
                .copied()
                .zip(fragment_ends[start..end].iter().copied())
                .collect(),
        }));
    }
    let original_slots = slots.clone();
    let deadline = if max_millis == 0 {
        Some(Instant::now())
    } else {
        Some(Instant::now() + Duration::from_millis(max_millis))
    };
    let mut search = ChainSearch {
        day_count,
        seconds,
        quota_limits: quotas,
        preferred_starts: preferred,
        reworkable,
        priority_ranks: ranks,
        allowed_days: allowed,
        window_offsets,
        window_starts,
        window_ends,
        slots,
        max_branches,
        max_depth,
        deadline,
        visited: 0,
        exhausted: false,
        steps: Vec::new(),
    };
    let success = search.try_place(target_order, &vec![false; order_count], 0);
    if !success {
        search.slots = original_slots;
        search.steps.clear();
    }

    let total_fragments = search
        .slots
        .iter()
        .filter_map(|slot| slot.as_ref())
        .map(|slot| slot.fragments.len())
        .sum::<usize>();
    if total_fragments > out_fragment_capacity || search.steps.len() > out_step_capacity {
        return -1;
    }
    let out_days = slice::from_raw_parts_mut(out_slot_days, order_count);
    let out_offsets = slice::from_raw_parts_mut(out_fragment_offsets, order_count + 1);
    let out_starts = slice::from_raw_parts_mut(out_fragment_starts, out_fragment_capacity);
    let out_ends = slice::from_raw_parts_mut(out_fragment_ends, out_fragment_capacity);
    let mut fragment_cursor = 0;
    out_offsets[0] = 0;
    for (index, slot) in search.slots.iter().enumerate() {
        out_days[index] = slot.as_ref().map_or(-1, |slot| slot.day);
        if let Some(slot) = slot {
            for &(start, end) in &slot.fragments {
                out_starts[fragment_cursor] = start;
                out_ends[fragment_cursor] = end;
                fragment_cursor += 1;
            }
        }
        out_offsets[index + 1] = fragment_cursor;
    }

    *out_step_count = search.steps.len();
    for (index, step) in search.steps.iter().enumerate() {
        *out_step_preempted_by.add(index) = step.preempted_by;
        *out_step_moved.add(index) = step.moved;
        *out_step_old_day.add(index) = step.old_slot.day;
        *out_step_old_start.add(index) = step.old_slot.fragments[0].0;
        *out_step_old_end.add(index) = step.old_slot.fragments.last().unwrap().1;
        *out_step_new_day.add(index) = step.new_slot.day;
        *out_step_new_start.add(index) = step.new_slot.fragments[0].0;
        *out_step_new_end.add(index) = step.new_slot.fragments.last().unwrap().1;
    }
    *out_visited = search.visited;
    *out_exhausted = u8::from(search.exhausted);
    i32::from(success)
}

#[cfg(test)]
mod tests {
    use super::{free_intervals, ChainSearch, Slot};
    use std::time::{Duration, Instant};

    #[test]
    fn subtracts_and_merges_occupied_intervals() {
        let mut occupied = vec![(12, 15), (5, 10), (9, 11)];
        assert_eq!(
            free_intervals(&mut occupied, &[(0, 20)]),
            vec![(0, 5), (11, 12), (15, 20)]
        );
    }

    #[test]
    fn recursive_chain_moves_two_orders() {
        let seconds = [2, 2, 2, 9, 7, 9, 7];
        let quotas = [-1; 7];
        let preferred = [-1; 7];
        let reworkable = [0, 1, 1, 0, 0, 0, 0];
        let ranks = [0, 1, 2, 3, 4, 5, 6];
        let allowed = [
            0, 1, 0, 0, 0, 0, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 0, 1, 1, 1, 1, 1, 1, 1, 1, 1,
            1, 1, 1, 1, 1, 1,
        ];
        let window_offsets = [0, 1, 2, 3, 4, 5, 6, 7];
        let window_starts = [0; 7];
        let window_ends = [9; 7];
        let slots = vec![
            None,
            Some(Slot {
                day: 1,
                fragments: vec![(7, 9)],
            }),
            Some(Slot {
                day: 3,
                fragments: vec![(7, 9)],
            }),
            Some(Slot {
                day: 0,
                fragments: vec![(0, 7)],
            }),
            Some(Slot {
                day: 1,
                fragments: vec![(0, 7)],
            }),
            Some(Slot {
                day: 2,
                fragments: vec![(0, 9)],
            }),
            Some(Slot {
                day: 3,
                fragments: vec![(0, 7)],
            }),
        ];
        let mut search = ChainSearch {
            day_count: 5,
            seconds: &seconds,
            quota_limits: &quotas,
            preferred_starts: &preferred,
            reworkable: &reworkable,
            priority_ranks: &ranks,
            allowed_days: &allowed,
            window_offsets: &window_offsets,
            window_starts: &window_starts,
            window_ends: &window_ends,
            slots,
            max_branches: 100,
            max_depth: 8,
            deadline: Some(Instant::now() + Duration::from_secs(1)),
            visited: 0,
            exhausted: false,
            steps: Vec::new(),
        };
        assert!(search.try_place(0, &[false; 7], 0));
        assert_eq!(
            search
                .steps
                .iter()
                .map(|step| step.moved)
                .collect::<Vec<_>>(),
            vec![2, 1]
        );
        assert_eq!(search.slots[0].as_ref().unwrap().day, 1);
        assert_eq!(search.slots[1].as_ref().unwrap().day, 3);
        assert_eq!(search.slots[2].as_ref().unwrap().day, 4);
    }
}
