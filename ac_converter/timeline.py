"""Unified timeline builder for Adobe Connect sessions (RTMPS JSON and local ZIP XML)."""

from __future__ import annotations

import copy
import glob
import json
import os
import re
from typing import Any, Callable

from .models import ContentAsset, SessionTimeline, SlideSegment, TimelineClip

MEMENTO_KV_RE = re.compile(r"\|([A-Za-z0-9_]+)-([^|]*)")
SO_CTID_RE = re.compile(r"/(\d+)_")
WB_PAGE_RE = re.compile(r"^set_WB_So_(\d+)$")

WB_STROKE_COALESCE_MS = 250
PAUSE_GAP_MERGE_THRESHOLD_MS = 2000


def parse_pdf_memento(memento: str) -> tuple[int, int]:
    """
    Parse Adobe Connect PDF viewer memento strings such as:
      "|rotn-0|tPgNum-2|bPgNum-4|tPgPct-0.9771|bPgPct-0.0450|zmR-1|..."

    Uses the visible viewport midpoint across (tPgNum + tPgPct) and (bPgNum + bPgPct)
    so scrolled PDF views pick the page actually dominating the screen rather than
    a tiny sliver of the previous page at the top edge.

    Returns:
        (page_index_0based, rotation_degrees)
    """
    kv = dict(MEMENTO_KV_RE.findall(memento or ""))

    def _safe_float(key: str, default: float) -> float:
        raw = kv.get(key)
        if raw is None:
            return default
        try:
            val = float(raw)
            if val != val:  # NaN guard
                return default
            return val
        except ValueError:
            return default

    t_pg = max(0, int(_safe_float("tPgNum", 0.0)))
    if "bPgNum" in kv:
        b_pg = max(t_pg, int(_safe_float("bPgNum", float(t_pg))))
    else:
        b_pg = t_pg

    if b_pg > t_pg and ("tPgPct" in kv or "bPgPct" in kv):
        t_pct = max(0.0, min(1.0, _safe_float("tPgPct", 0.0)))
        b_pct = max(0.0, min(1.0, _safe_float("bPgPct", 0.0)))
        mid = ((t_pg + t_pct) + (b_pg + b_pct)) / 2.0
        page_idx = max(t_pg, min(b_pg, int(mid)))
    else:
        page_idx = t_pg

    rotation = int(_safe_float("rotn", 0.0)) % 360
    return page_idx, rotation


def _extract_ppt_change(changes: list[dict[str, Any]]) -> tuple[int | None, str | None]:
    """Extract (0-based slide_index, optional slide_title) from a setPptLoaderSo change list."""
    slide_idx: int | None = None
    anim_slide_idx: int | None = None
    title: str | None = None

    for ch in changes:
        if not isinstance(ch, dict):
            continue
        name = ch.get("name")
        new_val = ch.get("newValue")
        if name in ("slideIndex", "anyChangeSlideIndex") and isinstance(new_val, (int, float)):
            slide_idx = max(0, int(new_val))
        elif name == "animationState" and isinstance(new_val, str) and "_" in new_val:
            head = new_val.split("_", 1)[0]
            if head.isdigit():
                anim_slide_idx = int(head)
        elif name == "slideTitle" and isinstance(new_val, str):
            title = new_val.strip()

    if slide_idx is None and anim_slide_idx is not None:
        has_only_volume = all(
            isinstance(ch, dict) and ch.get("name") in ("volume", "changedBy", "isPlaying")
            for ch in changes
        )
        if not has_only_volume:
            slide_idx = anim_slide_idx

    return slide_idx, title


class TimeCompactor:
    """
    Maps raw recording timestamps onto a Pause/Resume-compacted playback timeline.
    When a session has only 1 continuous epoch, acts as an identity mapping.
    """

    def __init__(self, active_epochs: list[tuple[int, int]]):
        merged: list[tuple[int, int]] = []
        for s, e in sorted(active_epochs):
            s_i = max(0, int(s))
            e_i = max(s_i, int(e))
            if e_i <= s_i:
                continue
            if merged and s_i <= merged[-1][1] + PAUSE_GAP_MERGE_THRESHOLD_MS:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e_i))
            else:
                merged.append((s_i, e_i))

        self.epochs: list[tuple[int, int]] = merged
        self.out_starts: list[int] = []
        acc = 0
        for s, e in self.epochs:
            self.out_starts.append(acc)
            acc += (e - s)
        self.total_ms: int = acc

    @property
    def is_compacted(self) -> bool:
        return len(self.epochs) >= 2 or (
            len(self.epochs) == 1 and self.epochs[0][0] > 5000
        )

    def map_ms(self, raw_ms: int) -> int:
        if not self.epochs:
            return max(0, int(raw_ms))
        t = int(raw_ms)
        if t <= self.epochs[0][0]:
            return 0
        for idx, (s, e) in enumerate(self.epochs):
            if t < s:
                # Inside pause gap before epoch `idx` -> snap cleanly to seam
                return self.out_starts[idx]
            if s <= t <= e:
                return self.out_starts[idx] + (t - s)
        return self.total_ms


def _normalize_pod_stream(
    pod_events: list[dict[str, Any]],
) -> tuple[str, int, int, list[dict[str, Any]]]:
    """
    Inspect a single pod stream JSON (e.g. ftcontent9.json) and convert all its events
    from stream-local `time_ms` to global session timestamps using `playEvent.time`.

    Returns:
        (pod_so_key, epoch_start_ms, epoch_end_ms, normalized_events)
    """
    pod_so_key = "default_content_pod"
    epoch_start_ms: int | None = None
    meta_dur_ms = 0
    max_local_ms = 0

    for ev in pod_events:
        raw_local = int(ev.get("time_ms", 0))
        if raw_local < 0 or raw_local >= 0xF0000000:
            continue
        local_ms = raw_local
        if local_ms > max_local_ms:
            max_local_ms = local_ms

        vals = ev.get("values")
        if not isinstance(vals, list) or not vals:
            continue

        head = vals[0]
        if head == "onMetaData" and len(vals) > 1 and isinstance(vals[1], dict):
            dur = vals[1].get("duration")
            if isinstance(dur, (int, float)) and dur > 0:
                meta_dur_ms = max(meta_dur_ms, int(round(float(dur) * 1000.0)))
        elif head == "playEvent" and len(vals) >= 2 and isinstance(vals[1], dict):
            ev_t = vals[1].get("time")
            if epoch_start_ms is None and isinstance(ev_t, (int, float)) and ev_t >= 0:
                # Only treat first playEvent time as epoch start if it clearly reflects an offset (> 2s)
                # or local_ms == 0; small initial startup offsets (< 2s) at t=0 stay anchored at 0.
                inferred = max(0, int(round(float(ev_t))) - local_ms)
                epoch_start_ms = 0 if inferred < 2000 else inferred

            if len(vals) >= 4 and vals[2] == "__registerSo__" and isinstance(vals[3], list):
                for entry in vals[3]:
                    if isinstance(entry, dict) and entry.get("soEventName") == "setContentSo":
                        so_name = str(entry.get("soName", "")).strip()
                        if so_name:
                            pod_so_key = so_name

    start_ms = epoch_start_ms if epoch_start_ms is not None else 0
    local_span = max(meta_dur_ms, max_local_ms)
    end_ms = start_ms + local_span

    norm_events: list[dict[str, Any]] = []
    for ev in pod_events:
        raw_local = int(ev.get("time_ms", 0))
        if raw_local < 0 or raw_local >= 0xF0000000:
            continue
        local_ms = raw_local
        vals = ev.get("values")
        if not isinstance(vals, list) or not vals:
            continue

        # Initial state dump at local_ms == 0 applies atomically at epoch start_ms;
        # subsequent events in resumed epochs prefer exact global playEvent.time.
        if local_ms == 0:
            global_ms = start_ms
        else:
            global_ms = start_ms + local_ms
            if start_ms > 0 and vals[0] == "playEvent" and len(vals) >= 2 and isinstance(vals[1], dict):
                ev_t = vals[1].get("time")
                if isinstance(ev_t, (int, float)) and ev_t >= start_ms:
                    global_ms = int(round(float(ev_t)))

        if global_ms > end_ms:
            end_ms = global_ms

        norm_events.append({"time_ms": global_ms, "values": vals})

    return pod_so_key, start_ms, end_ms, norm_events


def _snapshot_wb_shapes(shapes_dict: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a depth-sorted snapshot list of active whiteboard shapes."""
    if not shapes_dict:
        return []
    ordered = sorted(
        shapes_dict.values(),
        key=lambda sh: (float(sh.get("depth", 0.0) or 0.0), str(sh.get("__id__", ""))),
    )
    return [copy.deepcopy(sh) for sh in ordered]


def _wb_signature(shapes_list: list[dict[str, Any]]) -> str:
    """Fast deterministic signature for comparing whether two whiteboard states are identical."""
    if not shapes_list:
        return ""
    return json.dumps(shapes_list, sort_keys=True, separators=(",", ":"))


def parse_pod_slide_events(
    pod_events: list[dict[str, Any]],
    contents: dict[str, ContentAsset] | None = None,
    total_duration_ms: int = 0,
    compactor: TimeCompactor | None = None,
) -> tuple[list[SlideSegment], int]:
    """
    Reconstruct the chronological slide + whiteboard timeline from one or more merged
    pod streams (e.g. ftcontent1.json + ftcontent5.json + ...).

    Returns:
        (segments, max_observed_ms)
    """
    contents = contents or {}
    meta_duration_ms = 0
    max_event_ms = 0

    active_ct_id = ""
    page_by_ct: dict[str, int] = {}
    rot_by_ct: dict[str, int] = {}
    title_by_ct: dict[str, str] = {}
    so_ct_map: dict[str, str] = {}

    # Whiteboard state: wb_shapes[ct_id][page_index][shape_id] = shape_dict
    wb_shapes: dict[str, dict[int, dict[str, dict[str, Any]]]] = {}
    wb_native_size_by_ct: dict[str, tuple[float, float]] = {}

    # Raw transitions: (time_ms, ct_id, page_index, rotation, title, wb_snapshot, wb_sig, wb_native_size)
    transitions: list[tuple[int, str, int, int, str, list[dict[str, Any]], str, tuple[float, float]]] = []

    def _map_t(raw_ms: int) -> int:
        return compactor.map_ms(raw_ms) if compactor is not None else max(0, int(raw_ms))

    def _record_state(raw_ts_ms: int) -> None:
        ts_ms = _map_t(raw_ts_ms)
        if active_ct_id:
            pg = page_by_ct.get(active_ct_id, 0)
            rot = rot_by_ct.get(active_ct_id, 0)
            title = title_by_ct.get(active_ct_id, "")
            if not title and active_ct_id in contents:
                title = contents[active_ct_id].name
            page_shapes = wb_shapes.get(active_ct_id, {}).get(pg, {})
            snap = _snapshot_wb_shapes(page_shapes)
            sig = _wb_signature(snap)
            nsize = wb_native_size_by_ct.get(active_ct_id, (0.0, 0.0))
            state = (ts_ms, active_ct_id, pg, rot, title, snap, sig, nsize)
        else:
            state = (ts_ms, "", 0, 0, "", [], "", (0.0, 0.0))

        # Coalesce multiple updates at the exact same timestamp, or rapid whiteboard-only strokes
        # within WB_STROKE_COALESCE_MS on the same slide/page.
        if transitions:
            prev = transitions[-1]
            if prev[0] == ts_ms:
                transitions[-1] = state
                return
            if (
                prev[1:4] == state[1:4]
                and prev[6] != state[6]
                and (ts_ms - prev[0]) < WB_STROKE_COALESCE_MS
            ):
                transitions[-1] = (prev[0], state[1], state[2], state[3], state[4] or prev[4], state[5], state[6], state[7])
                return

        transitions.append(state)

    sorted_events = sorted(pod_events, key=lambda e: int(e.get("time_ms", 0)))

    for ev in sorted_events:
        raw_ts_ms = max(0, int(ev.get("time_ms", 0)))
        if raw_ts_ms > max_event_ms:
            max_event_ms = raw_ts_ms

        vals = ev.get("values")
        if not isinstance(vals, list) or not vals:
            continue

        head = vals[0]
        if head == "onMetaData" and len(vals) > 1 and isinstance(vals[1], dict):
            dur = vals[1].get("duration")
            if isinstance(dur, (int, float)) and dur > 0:
                meta_duration_ms = max(meta_duration_ms, int(round(float(dur) * 1000.0)))
            continue

        if head != "playEvent" or len(vals) < 4:
            continue

        event_kind = str(vals[2])
        payload = vals[3]

        if event_kind == "__registerSo__" and isinstance(payload, list):
            for entry in payload:
                if not isinstance(entry, dict):
                    continue
                so_ev = str(entry.get("soEventName", ""))
                so_name = str(entry.get("soName", ""))
                m = SO_CTID_RE.search(so_name)
                if so_ev and m:
                    so_ct_map[so_ev] = m.group(1)
            continue

        if event_kind == "setContentSo" and isinstance(payload, list):
            ct_changed = False
            for ch in payload:
                if not isinstance(ch, dict) or ch.get("name") != "ctID":
                    continue
                new_val = ch.get("newValue")
                if new_val is None:
                    new_ct = ""
                else:
                    try:
                        ct_num = int(float(new_val))
                        new_ct = str(ct_num) if ct_num > 0 else ""
                    except (TypeError, ValueError):
                        new_ct = ""
                active_ct_id = new_ct
                ct_changed = True
            if ct_changed:
                _record_state(raw_ts_ms)
            continue

        if event_kind == "setPdfContentSo" and isinstance(payload, list):
            target_ct = active_ct_id or so_ct_map.get("setPdfContentSo", "")
            for ch in payload:
                if not isinstance(ch, dict) or ch.get("name") != "memento":
                    continue
                memento = ch.get("newValue")
                if isinstance(memento, str) and memento.strip():
                    pg, rot = parse_pdf_memento(memento)
                    if target_ct:
                        page_by_ct[target_ct] = pg
                        rot_by_ct[target_ct] = rot
                        if active_ct_id == target_ct:
                            _record_state(raw_ts_ms)
            continue

        if event_kind == "setPptLoaderSo" and isinstance(payload, list):
            target_ct = active_ct_id or so_ct_map.get("setPptLoaderSo", "")
            slide_idx, title = _extract_ppt_change(payload)
            if target_ct and title:
                title_by_ct[target_ct] = title
            if target_ct and slide_idx is not None:
                page_by_ct[target_ct] = slide_idx
                if active_ct_id == target_ct:
                    _record_state(raw_ts_ms)
            continue

        if event_kind == "setWBSo" and isinstance(payload, list):
            target_ct = active_ct_id or so_ct_map.get("setWBSo", "")
            if target_ct:
                cur_w, cur_h = wb_native_size_by_ct.get(target_ct, (0.0, 0.0))
                size_updated = False
                for ch in payload:
                    if not isinstance(ch, dict):
                        continue
                    cname = ch.get("name")
                    nval = ch.get("newValue")
                    if cname == "nativeWidth" and isinstance(nval, (int, float)) and nval > 0:
                        cur_w = float(nval)
                        size_updated = True
                    elif cname == "nativeHeight" and isinstance(nval, (int, float)) and nval > 0:
                        cur_h = float(nval)
                        size_updated = True
                    elif cname == "currentPage" and isinstance(nval, (int, float)):
                        # Use setWBSo.currentPage for standalone whiteboards (non-PDF)
                        asset = contents.get(target_ct)
                        if asset and (asset.content_type or "").lower() == "wb":
                            page_by_ct[target_ct] = max(0, int(nval))
                            if active_ct_id == target_ct:
                                _record_state(raw_ts_ms)
                if size_updated:
                    wb_native_size_by_ct[target_ct] = (cur_w, cur_h)
            continue

        m_wb = WB_PAGE_RE.match(event_kind)
        if m_wb and isinstance(payload, list):
            target_ct = active_ct_id or so_ct_map.get(event_kind, "") or so_ct_map.get("setWBSo", "")
            if not target_ct:
                continue
            wb_page = int(m_wb.group(1))
            ct_pages = wb_shapes.setdefault(target_ct, {})
            page_dict = ct_pages.setdefault(wb_page, {})
            changed = False

            for ch in payload:
                if not isinstance(ch, dict):
                    continue
                sid = str(ch.get("name", ""))
                if not sid or sid in ("lastDepthOnPage", "tID", "uID"):
                    continue
                code = str(ch.get("code", ""))
                nval = ch.get("newValue")

                if code == "delete" or nval is None:
                    if sid in page_dict:
                        del page_dict[sid]
                        changed = True
                elif isinstance(nval, dict) and (
                    "type" in nval or "pts" in nval or ("x" in nval and "y" in nval)
                ):
                    sh_copy = copy.deepcopy(nval)
                    sh_copy["__id__"] = sid
                    page_dict[sid] = sh_copy
                    changed = True

            if changed and active_ct_id == target_ct and page_by_ct.get(target_ct, 0) == wb_page:
                _record_state(raw_ts_ms)
            continue

    if compactor is not None:
        effective_end_ms = max(compactor.total_ms, total_duration_ms)
    else:
        effective_end_ms = max(total_duration_ms, meta_duration_ms, max_event_ms)

    if not transitions:
        return [], effective_end_ms

    # Merge consecutive identical visual states (same ct_id, page, rotation, AND whiteboard signature)
    deduped: list[tuple[int, str, int, int, str, list[dict[str, Any]], str, tuple[float, float]]] = []
    for item in transitions:
        if deduped and deduped[-1][1:4] == item[1:4] and deduped[-1][6] == item[6]:
            if not deduped[-1][4] and item[4]:
                prev = deduped[-1]
                deduped[-1] = (prev[0], prev[1], prev[2], prev[3], item[4], prev[5], prev[6], prev[7])
            continue
        deduped.append(item)

    if deduped[0][0] > 0:
        deduped.insert(0, (0, "", 0, 0, "", [], "", (0.0, 0.0)))

    segments: list[SlideSegment] = []
    for idx, (t_start, ct_id, pg, rot, title, wb_snap, _sig, wb_nsize) in enumerate(deduped):
        t_end = deduped[idx + 1][0] if idx + 1 < len(deduped) else effective_end_ms
        if t_end <= t_start:
            continue
        segments.append(
            SlideSegment(
                start_ms=t_start,
                end_ms=t_end,
                ct_id=ct_id,
                page_index=pg,
                rotation=rot,
                title=title,
                wb_shapes=wb_snap,
                wb_native_size=wb_nsize,
            )
        )

    return segments, effective_end_ms


def _fill_blank_slide_gaps(
    primary: list[SlideSegment],
    secondary: list[SlideSegment],
) -> list[SlideSegment]:
    """
    Fill blank (`ct_id == ""`) intervals in `primary` using active (`ct_id != ""`)
    slide segments from a secondary Share pod (e.g. when the host switches Share pods).
    """
    if not primary:
        return list(secondary)
    active_sec = [s for s in secondary if s.ct_id and s.end_ms > s.start_ms]
    if not active_sec:
        return primary

    merged: list[SlideSegment] = []
    for seg in primary:
        if seg.ct_id or seg.end_ms <= seg.start_ms:
            merged.append(seg)
            continue

        cursor = seg.start_ms
        for sec in active_sec:
            if sec.end_ms <= cursor:
                continue
            if sec.start_ms >= seg.end_ms:
                break
            ov_s = max(cursor, sec.start_ms)
            ov_e = min(seg.end_ms, sec.end_ms)
            if ov_s > cursor:
                merged.append(SlideSegment(start_ms=cursor, end_ms=ov_s, ct_id=""))
            if ov_e > ov_s:
                merged.append(
                    SlideSegment(
                        start_ms=ov_s,
                        end_ms=ov_e,
                        ct_id=sec.ct_id,
                        page_index=sec.page_index,
                        rotation=sec.rotation,
                        title=sec.title,
                        wb_shapes=copy.deepcopy(sec.wb_shapes),
                        wb_native_size=sec.wb_native_size,
                    )
                )
                cursor = ov_e
        if cursor < seg.end_ms:
            merged.append(SlideSegment(start_ms=cursor, end_ms=seg.end_ms, ct_id=""))

    return merged


def _parse_legacy_mainstream_xml(
    xml_path: str, file_stems: list[str]
) -> tuple[dict[str, tuple[int, int | None]], int]:
    """Parse Adobe Connect mainstream.xml (used by local ZIP archives)."""
    with open(xml_path, "r", encoding="utf-8", errors="ignore") as f:
        xml_content = f.read()

    messages = re.findall(
        r'<Message\b[^>]*\btime="(\d+)"[^>]*>(.*?)</Message>',
        xml_content,
        re.DOTALL,
    )
    max_xml_ms = max((int(t) for t, _ in messages), default=0)

    stream_info: dict[str, tuple[int, int | None]] = {}
    for stem in file_stems:
        start_ms: int | None = None
        end_ms: int | None = None
        first_seen_ms: int | None = None
        pattern = re.compile(rf"\b{re.escape(stem)}\b")

        for time_str, body in messages:
            if pattern.search(body):
                t_ms = int(time_str)
                if first_seen_ms is None:
                    first_seen_ms = t_ms
                if "streamAdded" in body and start_ms is None:
                    start_ms = t_ms
                elif "streamRemoved" in body:
                    end_ms = t_ms

        if start_ms is None:
            start_ms = first_seen_ms if first_seen_ms is not None else 0
        stream_info[stem] = (start_ms, end_ms)

    return stream_info, max_xml_ms


def build_session_timeline(
    work_dir: str,
    probe_fn: Callable[[str], tuple[bool, bool, float]] | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> SessionTimeline:
    """
    Build a unified SessionTimeline from either:
      - an RTMPS v2 work directory (`manifest.json`, `mainstream.json`, `ftcontent*.json`, `*.flv`)
      - a local extracted ZIP directory (`mainstream.xml`, `*.flv`)

    Automatically merges multi-part Pause/Resume `ftcontent*.json` streams using global
    timestamps and compacts paused dead-air gaps so duration matches Adobe Connect's player.
    """
    manifest_path = os.path.join(work_dir, "manifest.json")
    mainstream_json_path = os.path.join(work_dir, "mainstream.json")
    mainstream_xml_path = os.path.join(work_dir, "mainstream.xml")

    contents: dict[str, ContentAsset] = {}
    manifest_media: dict[str, dict[str, Any]] = {}
    pod_event_files: list[str] = []
    max_ms = 0

    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as mf:
            manifest = json.load(mf)
        for cid, cdata in (manifest.get("contents") or {}).items():
            contents[str(cid)] = ContentAsset.from_dict(cdata)
        for m in manifest.get("media_streams") or []:
            stem = str(m.get("stem", ""))
            if stem:
                manifest_media[stem] = m
        for p in manifest.get("pod_streams") or []:
            ep = p.get("events_path", "")
            if ep and os.path.exists(ep):
                pod_event_files.append(ep)
            elif p.get("file_name"):
                cand = os.path.join(work_dir, f"{str(p['file_name']).lower()}.json")
                if os.path.exists(cand):
                    pod_event_files.append(cand)

    if not pod_event_files:
        pod_event_files = sorted(glob.glob(os.path.join(work_dir, "ftcontent*.json")))

    if os.path.exists(mainstream_json_path):
        with open(mainstream_json_path, "r", encoding="utf-8") as jf:
            ms_events = json.load(jf)
        for ev in ms_events:
            t_ms = int(ev.get("time_ms", 0))
            if 0 <= t_ms < 0xF0000000 and t_ms > max_ms:
                max_ms = t_ms
            vals = ev.get("values")
            if isinstance(vals, list) and len(vals) > 1 and vals[0] == "onMetaData" and isinstance(vals[1], dict):
                dur = vals[1].get("duration")
                if isinstance(dur, (int, float)) and dur > 0:
                    max_ms = max(max_ms, int(round(float(dur) * 1000.0)))

    raw_audios = sorted(glob.glob(os.path.join(work_dir, "cameraVoip*.flv")))
    raw_videos = sorted(glob.glob(os.path.join(work_dir, "screenshare*.flv")))
    all_stems = [os.path.splitext(os.path.basename(f))[0] for f in (raw_audios + raw_videos)]

    xml_times: dict[str, tuple[int, int | None]] = {}
    if os.path.exists(mainstream_xml_path) and not manifest_media:
        xml_times, max_xml_ms = _parse_legacy_mainstream_xml(mainstream_xml_path, all_stems)
        max_ms = max(max_ms, max_xml_ms)

    def _lookup_times(stem: str) -> tuple[int, int | None]:
        if stem in manifest_media:
            m = manifest_media[stem]
            s = int(m.get("start_ms", 0) or 0)
            e_raw = m.get("end_ms")
            e = int(e_raw) if e_raw is not None else None
            return s, e
        return xml_times.get(stem, (0, None))

    audio_clips: list[TimelineClip] = []
    for af in raw_audios:
        if os.path.getsize(af) < 1024:
            continue
        stem = os.path.splitext(os.path.basename(af))[0]
        dur = 0.0
        if probe_fn:
            has_aud, _, dur = probe_fn(af)
            if not has_aud:
                if log_fn:
                    log_fn(f"[-] Skipped silent/invalid audio file: {os.path.basename(af)}")
                continue
        s_ms, e_ms = _lookup_times(stem)
        clip_end = e_ms if e_ms is not None else (s_ms + int(round(dur * 1000.0)) if dur > 0 else None)
        if clip_end is not None:
            max_ms = max(max_ms, clip_end)
        if dur > 0:
            max_ms = max(max_ms, s_ms + int(round(dur * 1000.0)))
        audio_clips.append(
            TimelineClip(
                stem=stem,
                filepath=af,
                stream_type="cameraVoip",
                start_ms=s_ms,
                end_ms=clip_end,
                duration_s=dur,
            )
        )

    video_clips: list[TimelineClip] = []
    for vf in raw_videos:
        if os.path.getsize(vf) < 1024:
            continue
        stem = os.path.splitext(os.path.basename(vf))[0]
        dur = 0.0
        if probe_fn:
            _, has_vid, dur = probe_fn(vf)
            if not has_vid:
                if log_fn:
                    log_fn(f"[-] Skipped corrupted video file: {os.path.basename(vf)}")
                continue
        s_ms, e_ms = _lookup_times(stem)
        clip_end = e_ms if e_ms is not None else (s_ms + int(round(dur * 1000.0)) if dur > 0 else None)
        if clip_end is not None:
            max_ms = max(max_ms, clip_end)
        if dur > 0:
            max_ms = max(max_ms, s_ms + int(round(dur * 1000.0)))
        video_clips.append(
            TimelineClip(
                stem=stem,
                filepath=vf,
                stream_type="screenshare",
                start_ms=s_ms,
                end_ms=clip_end,
                duration_s=dur,
            )
        )

    # Load and group all FtContent* pod files by their Share pod ID (e.g. presenters/all/20_Content)
    pod_groups: dict[str, list[tuple[int, int, list[dict[str, Any]]]]] = {}
    for pod_file in pod_event_files:
        if "ftcontent" not in os.path.basename(pod_file).lower():
            continue
        with open(pod_file, "r", encoding="utf-8") as pf:
            raw_pod_events = json.load(pf)
        pod_key, ep_s, ep_e, norm_evs = _normalize_pod_stream(raw_pod_events)
        pod_groups.setdefault(pod_key, []).append((ep_s, ep_e, norm_evs))

    # Rank Share pod groups by total event richness (merging each pod's Pause/Resume epochs chronologically)
    ranked_groups = sorted(
        pod_groups.values(),
        key=lambda entries: sum(len(evs) for _, _, evs in entries),
        reverse=True,
    )

    # Build Pause/Resume (and late-start pre-roll) time compactor across all active pods & media clips
    compactor: TimeCompactor | None = None
    if ranked_groups:
        active_intervals: list[tuple[int, int]] = [
            (s, e) for entries in ranked_groups for s, e, _ in entries
        ]
        for clip in audio_clips + video_clips:
            c_end = clip.end_ms if clip.end_ms is not None else (clip.start_ms + int(round(clip.duration_s * 1000.0)))
            if c_end > clip.start_ms:
                active_intervals.append((clip.start_ms, c_end))

        cand_compactor = TimeCompactor(active_intervals)
        if cand_compactor.is_compacted:
            compactor = cand_compactor
            raw_span_s = max_ms / 1000.0
            comp_s = compactor.total_ms / 1000.0
            removed_s = max(0.0, raw_span_s - comp_s)
            if log_fn:
                log_fn(
                    f"[*] Detected {len(compactor.epochs)} recording segment(s); "
                    f"compacted {removed_s:.1f}s of dead/pause gaps -> active duration {comp_s:.1f}s."
                )

    best_slides: list[SlideSegment] = []
    if ranked_groups:
        for grp_idx, grp_entries in enumerate(ranked_groups):
            merged_pod_events: list[dict[str, Any]] = []
            for _ep_s, ep_e, evs in sorted(grp_entries, key=lambda x: x[0]):
                merged_pod_events.extend(evs)
                if compactor is None:
                    max_ms = max(max_ms, ep_e)

            target_dur = compactor.total_ms if compactor is not None else max_ms
            grp_slides, parsed_end_ms = parse_pod_slide_events(
                merged_pod_events,
                contents=contents,
                total_duration_ms=target_dur,
                compactor=compactor,
            )
            if compactor is None:
                max_ms = max(max_ms, parsed_end_ms)

            if grp_idx == 0:
                best_slides = grp_slides
            elif grp_slides:
                best_slides = _fill_blank_slide_gaps(best_slides, grp_slides)

        if compactor is not None:
            max_ms = compactor.total_ms

    # Apply Pause/Resume compaction to audio and screenshare clip positions
    if compactor is not None:
        for clip in audio_clips + video_clips:
            new_start = compactor.map_ms(clip.start_ms)
            if clip.end_ms is not None:
                new_end = compactor.map_ms(clip.end_ms)
                clip.end_ms = max(new_start, new_end)
            elif clip.duration_s > 0:
                clip.end_ms = new_start + int(round(clip.duration_s * 1000.0))
            clip.start_ms = new_start
            if clip.end_ms is not None:
                max_ms = max(max_ms, clip.end_ms)

    if best_slides and max_ms > best_slides[-1].end_ms:
        best_slides[-1].end_ms = max_ms

    has_real_slides = any(seg.ct_id for seg in best_slides)
    if has_real_slides:
        base_start_ms = 0
    else:
        all_starts = [c.start_ms for c in audio_clips] + [c.start_ms for c in video_clips]
        base_start_ms = min(all_starts) if all_starts else 0
        if base_start_ms > 0:
            for c in audio_clips:
                c.start_ms = max(0, c.start_ms - base_start_ms)
                if c.end_ms is not None:
                    c.end_ms = max(c.start_ms, c.end_ms - base_start_ms)
            for c in video_clips:
                c.start_ms = max(0, c.start_ms - base_start_ms)
                if c.end_ms is not None:
                    c.end_ms = max(c.start_ms, c.end_ms - base_start_ms)
            max_ms = max(0, max_ms - base_start_ms)

    audio_clips.sort(key=lambda c: c.start_ms)
    video_clips.sort(key=lambda c: c.start_ms)

    return SessionTimeline(
        total_duration_ms=max_ms,
        base_start_ms=base_start_ms,
        audio_clips=audio_clips,
        video_clips=video_clips,
        slide_segments=best_slides if has_real_slides else [],
        contents=contents,
    )
