"""竖屏取景（portrait crop）的全部领域逻辑。

工作流：
1. 剪辑师为全镜头填写一组固定的裁窗像素宽高；
2. 在需要保护的画格上标出主体框（像素坐标）；
3. 勾选「此格之后允许换构图」——只有这些位置可以成为切点；
4. 按镜头顺序把画格切成尽量少的段：每段共用一个固定裁窗，
   裁窗必须完全落在原图内，并包住段内所有主体框；
5. 排布成功后保存结果并提供裁后画面预览（切点标在段与段之间）。

规则要点：
- 主体框与切点都存储在 frames 行上，跟随稳定画格 ID；调序只改 position，
  因此主体框和切点会跟着原画格走。
- 带主体框的画格换图后（含补拍单确认替换），subject_stale 置 1；
  必须重新确认主体框，排布才会通过。
- 镜头内容一旦变化（顺序 / 图片 / 主体框 / 切点 / 裁窗），已保存排布的
  fingerprint 就对不上：页面提示重新排布，裁切预览路由也拒绝输出。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

from .services import list_frames
from .util import new_id, now_iso

MAX_CROP = 20000


class PortraitInputError(ValueError):
    """裁窗 / 主体框 / 切点输入不合法（可直接展示给剪辑师）。"""


# ---------------------------------------------------------------------------
# 基础读取
# ---------------------------------------------------------------------------

def get_settings(db) -> Any:
    return db.execute("SELECT * FROM portrait_settings WHERE id = 1").fetchone()


def _crop(settings) -> dict[str, int] | None:
    if settings is None:
        return None
    return {"w": int(settings["crop_w"]), "h": int(settings["crop_h"])}


def _box_of(frame) -> dict[str, int] | None:
    if frame["subject_x"] is None:
        return None
    return {
        "x": int(frame["subject_x"]),
        "y": int(frame["subject_y"]),
        "w": int(frame["subject_w"]),
        "h": int(frame["subject_h"]),
    }


def _key_of(frame) -> tuple:
    """排布用的画格键：身份 + 图片版本 + 主体框 + 切点 + 待确认状态。"""
    box = _box_of(frame)
    return (
        frame["id"],
        frame["sha256"],
        frame["subject_stale"],
        frame["cut_after"],
        (box["x"], box["y"], box["w"], box["h"]) if box else None,
    )


def _boxes_equal(a, b) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return all(int(a[k]) == int(b[k]) for k in ("x", "y", "w", "h"))


def _int_value(raw: Any, label: str) -> int:
    text = str(raw).strip() if raw is not None else ""
    if text == "":
        raise PortraitInputError(f"{label}不能为空")
    try:
        return int(text)
    except (TypeError, ValueError):
        raise PortraitInputError(f"{label}必须是整数像素值（收到「{text}」）") from None


def _validate_crop_size(crop_w: Any, crop_h: Any) -> tuple[int, int]:
    cw = _int_value(crop_w, "裁窗宽度")
    ch = _int_value(crop_h, "裁窗高度")
    if not (1 <= cw <= MAX_CROP) or not (1 <= ch <= MAX_CROP):
        raise PortraitInputError(f"裁窗尺寸需在 1–{MAX_CROP} 像素之间")
    return cw, ch


def _validate_box(box: Any, frame, index: int) -> dict[str, int] | None:
    if box is None:
        return None
    if isinstance(box, (list, tuple)):
        if len(box) != 4:
            raise PortraitInputError(f"第 {index} 格主体框需要 [x, y, 宽, 高] 四个值")
        box = {"x": box[0], "y": box[1], "w": box[2], "h": box[3]}
    if not isinstance(box, dict):
        raise PortraitInputError(f"第 {index} 格主体框格式无效")
    if all(box.get(k) in (None, "") for k in ("x", "y", "w", "h")):
        return None
    label = f"第 {index} 格「{frame['orig_name']}」主体框"
    x = _int_value(box.get("x"), f"{label}的 x")
    y = _int_value(box.get("y"), f"{label}的 y")
    w = _int_value(box.get("w"), f"{label}的宽")
    h = _int_value(box.get("h"), f"{label}的高")
    if w <= 0 or h <= 0:
        raise PortraitInputError(f"{label}的宽高必须大于 0")
    if x < 0 or y < 0:
        raise PortraitInputError(f"{label}的 x / y 不能为负数")
    if x + w > int(frame["width"]) or y + h > int(frame["height"]):
        raise PortraitInputError(
            f"{label}超出原图范围（原图 {frame['width']}×{frame['height']}，"
            f"主体框 x={x} y={y} w={w} h={h}）"
        )
    return {"x": x, "y": y, "w": w, "h": h}


# ---------------------------------------------------------------------------
# 输入解析（HTML 表单 / JSON API 共用）
# ---------------------------------------------------------------------------

def parse_form_inputs(db, form) -> tuple[int, int, list[dict[str, Any]]]:
    """从 HTML 表单读取裁窗与逐格设置。每格输入总会包含在结果里。"""
    frames = list_frames(db)
    crop_w = form.get("crop_w", "")
    crop_h = form.get("crop_h", "")
    inputs: list[dict[str, Any]] = []
    for i, frame in enumerate(frames, start=1):
        fid = frame["id"]
        raw = [form.get(f"box_x_{fid}"), form.get(f"box_y_{fid}"),
               form.get(f"box_w_{fid}"), form.get(f"box_h_{fid}")]
        blanks = [v is None or str(v).strip() == "" for v in raw]
        if all(blanks):
            box = None
        elif any(blanks):
            raise PortraitInputError(
                f"第 {i} 格「{frame['orig_name']}」的主体框需完整填写 x / y / 宽 / 高，"
                "或全部留空表示不标框。"
            )
        else:
            box = {"x": raw[0], "y": raw[1], "w": raw[2], "h": raw[3]}
        inputs.append({
            "id": fid,
            "box": box,
            "box_given": True,
            "cut_after": form.get(f"cut_after_{fid}") is not None,
            "reconfirm": form.get(f"reconfirm_{fid}") is not None,
        })
    return crop_w, crop_h, inputs


def parse_json_inputs(db, payload: dict) -> tuple[Any, Any, list[dict[str, Any]] | None]:
    """从 JSON 读取。frames 可选：只传要改的画格；不传则只改裁窗。"""
    crop_w = payload.get("crop_w")
    crop_h = payload.get("crop_h")
    frames = list_frames(db)
    index_by_id = {f["id"]: i for i, f in enumerate(frames, start=1)}
    raw_frames = payload.get("frames")
    if raw_frames is None:
        return crop_w, crop_h, None
    if not isinstance(raw_frames, list):
        raise PortraitInputError("frames 需要是数组")
    inputs: list[dict[str, Any]] = []
    for entry in raw_frames:
        if not isinstance(entry, dict):
            raise PortraitInputError("frames 的每一项需要是对象")
        fid = entry.get("id") or entry.get("frame_id")
        if fid not in index_by_id:
            raise PortraitInputError(f"画格不存在：{fid}")
        has_box = "box" in entry or "subject_box" in entry
        inputs.append({
            "id": fid,
            "box": entry.get("box", entry.get("subject_box")),
            "box_given": has_box,
            "cut_after": entry.get("cut_after"),
            "reconfirm": bool(entry.get("reconfirm")),
            "index": index_by_id[fid],
        })
    return crop_w, crop_h, inputs


# ---------------------------------------------------------------------------
# 保存设置
# ---------------------------------------------------------------------------

def apply_settings(db, crop_w: Any, crop_h: Any,
                   inputs: Iterable[dict[str, Any]] | None) -> dict[str, int]:
    """校验并保存裁窗、主体框、切点。

    - 带框画格换图后（subject_stale=1）若既没有勾选「重新确认」、框也没有变化，
      则保留 stale 标记，排布会被拦下；
    - 勾选重新确认或直接改框，都视为重新确认，stale 清零。
    """
    cw, ch = _validate_crop_size(crop_w, crop_h)
    frames = list_frames(db)
    by_id = {f["id"]: f for f in frames}
    index_by_id = {f["id"]: i for i, f in enumerate(frames, start=1)}

    prepared: list[dict[str, Any]] = []
    if inputs is not None:
        seen: set[str] = set()
        for inp in inputs:
            fid = inp.get("id")
            frame = by_id.get(fid)
            if frame is None:
                raise PortraitInputError(f"画格不存在或已被删除：{fid}")
            if fid in seen:
                raise PortraitInputError(f"画格重复提交：{fid}")
            seen.add(fid)
            index = int(inp.get("index") or index_by_id[fid])
            box = _validate_box(inp.get("box"), frame, index)
            prepared.append({
                "frame": frame,
                "index": index,
                "box": box,
                "box_given": bool(inp.get("box_given", True)),
                "cut_after": inp.get("cut_after"),
                "reconfirm": bool(inp.get("reconfirm")),
            })

    ts = now_iso()
    db.execute(
        """INSERT INTO portrait_settings (id, crop_w, crop_h, updated_at)
           VALUES (1, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               crop_w = excluded.crop_w,
               crop_h = excluded.crop_h,
               updated_at = excluded.updated_at""",
        (cw, ch, ts),
    )

    for item in prepared:
        frame = item["frame"]
        box = item["box"]
        old = _box_of(frame)
        # JSON API 未提交 box 字段时不改主体框；HTML 表单总是提交全部框字段
        box_given = item.get("box_given", True)
        if frame["subject_stale"] and not item["reconfirm"] and (
                not box_given or _boxes_equal(old, box)):
            pass  # 明确要求：带框画格换图后必须重新确认主体框
        elif box_given:
            db.execute(
                """UPDATE frames
                   SET subject_x = ?, subject_y = ?, subject_w = ?, subject_h = ?,
                       subject_stale = 0, updated_at = ?
                   WHERE id = ?""",
                (box["x"] if box else None, box["y"] if box else None,
                 box["w"] if box else None, box["h"] if box else None,
                 ts, frame["id"]),
            )
        if item["cut_after"] is not None:
            db.execute(
                "UPDATE frames SET cut_after = ? WHERE id = ?",
                (1 if item["cut_after"] else 0, frame["id"]),
            )
        if item["reconfirm"] and frame["subject_stale"]:
            db.execute("UPDATE frames SET subject_stale = 0 WHERE id = ?", (frame["id"],))
    db.commit()
    return {"w": cw, "h": ch}


def set_frame_box(db, frame_id: str, box: Any):
    """单个画格设置 / 清除主体框（API 用），会做边界校验。"""
    frames = list_frames(db)
    by_id = {f["id"]: f for f in frames}
    frame = by_id.get(frame_id)
    if frame is None:
        raise PortraitInputError(f"画格不存在：{frame_id}")
    index = [i for i, f in enumerate(frames, start=1) if f["id"] == frame_id][0]
    checked = _validate_box(box, frame, index)
    ts = now_iso()
    if checked is None:
        db.execute(
            """UPDATE frames SET subject_x=NULL, subject_y=NULL, subject_w=NULL,
               subject_h=NULL, subject_stale=0, updated_at=? WHERE id=?""",
            (ts, frame_id),
        )
    else:
        db.execute(
            """UPDATE frames
               SET subject_x=?, subject_y=?, subject_w=?, subject_h=?,
                   subject_stale=0, updated_at=?
               WHERE id=?""",
            (checked["x"], checked["y"], checked["w"], checked["h"], ts, frame_id),
        )
    db.commit()
    return checked


def set_frame_cut(db, frame_id: str, allowed: bool):
    frame = db.execute("SELECT * FROM frames WHERE id = ?", (frame_id,)).fetchone()
    if frame is None:
        raise PortraitInputError(f"画格不存在：{frame_id}")
    db.execute("UPDATE frames SET cut_after = ? WHERE id = ?",
               (1 if allowed else 0, frame_id))
    db.commit()


# ---------------------------------------------------------------------------
# 指纹：判断排布是否仍对应当前镜头
# ---------------------------------------------------------------------------

def fingerprint(db) -> str:
    settings = get_settings(db)
    crop = _crop(settings)
    frames = list_frames(db)
    payload = {
        "crop": crop,
        "frames": [{
            "id": f["id"],
            "sha256": f["sha256"],
            "width": int(f["width"]),
            "height": int(f["height"]),
            "box": _box_of(f),
            "stale": bool(f["subject_stale"]),
            "cut_after": bool(f["cut_after"]),
        } for f in frames],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# ---------------------------------------------------------------------------
# 排布计算
# ---------------------------------------------------------------------------

def _crop_window(frames_segment: list, cw: int, ch: int,
                 width: int, height: int) -> dict[str, int] | None:
    """求一个能包住段内全部主体框、且完全在原图内的裁窗。"""
    lo_x, hi_x = 0, width - cw
    lo_y, hi_y = 0, height - ch
    for frame in frames_segment:
        box = _box_of(frame)
        if box is None:
            continue
        # 裁窗 [x, x+cw] 必须包住 [box.x, box.x+box.w]：
        #   box.x + box.w - cw <= x <= box.x
        lo_x = max(lo_x, box["x"] + box["w"] - cw)
        hi_x = min(hi_x, box["x"])
        lo_y = max(lo_y, box["y"] + box["h"] - ch)
        hi_y = min(hi_y, box["y"])
    if lo_x > hi_x or lo_y > hi_y:
        return None
    return {"x": (lo_x + hi_x) // 2, "y": (lo_y + hi_y) // 2, "w": cw, "h": ch}


def _label_of(frames: list, index: int) -> str:
    f = frames[index]
    return f"第 {index + 1} 格「{f['orig_name']}」"


def _region_conflict(code: str, start: int, end: int, frames: list,
                     message: str) -> dict[str, Any]:
    return {
        "code": code,
        "start": start,
        "end": end,
        "frame_ids": [f["id"] for f in frames[start:end + 1]],
        "frames": [{"index": i + 1, "id": frames[i]["id"], "name": frames[i]["orig_name"]}
                   for i in range(start, end + 1)],
        "message": message,
    }


def _region_label(start: int, end: int) -> str:
    return f"第 {start + 1} 格" if start == end else f"第 {start + 1}–{end + 1} 格"


def compute_plan(db) -> dict[str, Any]:
    """按镜头顺序求换构图次数最少的排布；成功则保存排布，失败记录冲突。"""
    settings = get_settings(db)
    if settings is None:
        raise PortraitInputError("请先填写裁窗像素宽高，再计算排布。")
    cw, ch = int(settings["crop_w"]), int(settings["crop_h"])
    frames = list_frames(db)
    if not frames:
        raise PortraitInputError("镜头里还没有画格，无法排布竖屏取景。")

    fp = fingerprint(db)
    conflicts: list[dict[str, Any]] = []
    segments: list[dict[str, int]] = []

    # ---- 1) 带框画格换图后未重新确认 ----
    for i, frame in enumerate(frames):
        if frame["subject_stale"] and _box_of(frame) is not None:
            conflicts.append(_region_conflict(
                "subject_stale", i, i, frames,
                f"{_label_of(frames, i)}换图后主体框尚未重新确认，"
                "请重新确认主体框后再排布。",
            ))

    # ---- 2) 原图尺寸必须一致（竖屏取景按同一原图坐标系处理）----
    dims = sorted({(int(f["width"]), int(f["height"])) for f in frames})
    if len(dims) > 1:
        detail = "、".join(f"{w}×{h}" for w, h in dims)
        conflicts.append(_region_conflict(
            "frame_size_mismatch", 0, len(frames) - 1, frames,
            f"镜头内画格尺寸不一致（{detail}）；竖屏取景要求所有画格尺寸相同。",
        ))
        width, height = dims[0]
    else:
        width, height = dims[0]

    # ---- 3) 裁窗必须能放进原图 ----
    if cw > width or ch > height:
        conflicts.append(_region_conflict(
            "crop_exceeds_frame", 0, len(frames) - 1, frames,
            f"裁窗 {cw}×{ch} 超出原图 {width}×{height}；裁窗必须完全落在原图内。",
        ))

    if not conflicts:
        allowed = [bool(f["cut_after"]) for f in frames]
        keys = [_key_of(f) for f in frames]
        n = len(frames)
        pos = 0
        while pos < n:
            # 单格都装不下：主体框大于裁窗，直接标冲突
            win = _crop_window([frames[pos]], cw, ch, width, height)
            if win is None:
                conflicts.append(_region_conflict(
                    "subject_exceeds_crop", pos, pos, frames,
                    f"冲突区段：{_region_label(pos, pos)}的主体框比裁窗 "
                    f"{cw}×{ch} 大，单个裁窗包不住。",
                ))
                pos += 1
                continue

            # 尽量向后延伸，直到加入下一格后无可用裁窗
            end = pos
            while end + 1 < n:
                trial = _crop_window(frames[pos:end + 2], cw, ch, width, height)
                if trial is None:
                    break
                end += 1
                win = trial

            # 段尾必须是 true 切点或镜头末尾。
            # 候选 = pos..end-1 中允许换构图的位置；若 end 本身允许换构图，
            # 或 end 已经是最后一格，也可以在这里收段。
            # 选最靠后的候选切点（贪心）即得换构图次数最少的排法。
            candidates = {k for k in range(pos, end) if allowed[k]}
            if allowed[end] or end == n - 1:
                candidates.add(end)
            if not candidates:
                next_allowed = next((k for k in range(end + 1, n - 1) if allowed[k]), None)
                region_end = next_allowed if next_allowed is not None else n - 1
                reason = (
                    f"冲突区段：{_region_label(pos, region_end)}。"
                    f"{_region_label(pos, end)}的主体框无法共用同一 {cw}×{ch} 裁窗"
                    f"（{_label_of(frames, end + 1)}加入后装不下），"
                    "而这一段之后没有勾选「允许换构图」的切点，排不开。"
                )
                conflicts.append(_region_conflict(
                    "no_allowed_cut", pos, region_end, frames, reason,
                ))
                if next_allowed is None:
                    break
                pos = next_allowed + 1
                continue

            cut = max(candidates)
            if cut == end:
                chosen = {"start": pos, "end": end, **win}
            else:
                piece = _crop_window(frames[pos:cut + 1], cw, ch, width, height)
                if piece is None:  # 理论上不会发生：cut <= end 时必然可行
                    raise PortraitInputError("内部错误：切分裁窗计算失败")
                chosen = {"start": pos, "end": cut, **piece}
            chosen["frame_keys"] = [k[0] for k in keys[pos:chosen["end"] + 1]]
            segments.append(chosen)
            pos = cut + 1

    ok = not conflicts
    ts = now_iso()
    if ok:
        cut_count = len(segments) - 1
        db.execute(
            """UPDATE portrait_settings
               SET last_attempt_at = ?, last_attempt_fingerprint = ?,
                   last_conflict_json = NULL
               WHERE id = 1""",
            (ts, fp),
        )
        # 页面只使用最新一次成功排布
        db.execute("DELETE FROM portrait_plans")
        db.execute(
            """INSERT INTO portrait_plans
               (id, created_at, crop_w, crop_h, fingerprint, cut_count, segments_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (new_id("p"), ts, cw, ch, fp, cut_count,
             json.dumps(segments, ensure_ascii=False)),
        )
    else:
        db.execute(
            """UPDATE portrait_settings
               SET last_attempt_at = ?, last_attempt_fingerprint = ?,
                   last_conflict_json = ?
               WHERE id = 1""",
            (ts, fp, json.dumps(conflicts, ensure_ascii=False)),
        )
    db.commit()

    return {
        "ok": ok,
        "conflicts": conflicts,
        "segments": segments,
        "cut_count": len(segments) - 1 if ok else 0,
        "fingerprint": fp,
        "frame_count": len(frames),
        "crop": {"w": cw, "h": ch},
        "frame_width": width,
        "frame_height": height,
    }


# ---------------------------------------------------------------------------
# 页面状态与裁后预览
# ---------------------------------------------------------------------------

def _frame_public(frame, index: int, plan_id: str | None = None) -> dict[str, Any]:
    from .util import short_sha
    out = {
        "id": frame["id"],
        "index": index,
        "name": frame["orig_name"],
        "width": int(frame["width"]),
        "height": int(frame["height"]),
        "box": _box_of(frame),
        "stale": bool(frame["subject_stale"]),
        "cut_after": bool(frame["cut_after"]),
        "url": f"/media/frame/{frame['id']}?v={short_sha(frame['sha256'], 12)}",
    }
    if plan_id:
        out["crop_url"] = (f"/media/portrait/{plan_id}/{frame['id']}.png"
                           f"?v={short_sha(frame['sha256'], 12)}")
    return out


def _latest_plan(db):
    return db.execute(
        "SELECT * FROM portrait_plans ORDER BY created_at DESC, rowid DESC LIMIT 1"
    ).fetchone()


def _build_preview(db, plan, frames: list) -> dict[str, Any]:
    """渲染排布结果。若段内画格集合与保存时不同（调序 / 增删），标出过期。"""
    raw_segments = json.loads(plan["segments_json"])
    current_ids = [f["id"] for f in frames]
    segments: list[dict[str, Any]] = []
    blocks_stale = False
    for number, seg in enumerate(raw_segments, start=1):
        start, end = int(seg["start"]), int(seg["end"])
        saved_keys = seg.get("frame_keys") or []
        segment_ids = current_ids[start:end + 1]
        if saved_keys and segment_ids != list(saved_keys):
            blocks_stale = True
        segment_frames = [_frame_public(frames[i], i + 1, plan["id"])
                          for i in range(start, end + 1)]
        segments.append({
            "number": number,
            "start": start,
            "end": end,
            "range_label": _region_label(start, end),
            "crop": {"x": int(seg["x"]), "y": int(seg["y"]),
                     "w": int(seg["w"]), "h": int(seg["h"])},
            "frames": segment_frames,
            "cut_label": f"切点：第 {end + 1} 格之后换构图",
        })
    return {
        "id": plan["id"],
        "created_at": plan["created_at"],
        "crop_w": int(plan["crop_w"]),
        "crop_h": int(plan["crop_h"]),
        "cut_count": int(plan["cut_count"]),
        "segments": segments,
        "total_frames": len(frames),
        "blocks_stale": blocks_stale,
    }


def build_state(db) -> dict[str, Any]:
    frames = list_frames(db)
    settings = get_settings(db)
    crop = _crop(settings)
    fp = fingerprint(db) if settings is not None else None
    frame_views = [_frame_public(f, i + 1) for i, f in enumerate(frames)]

    conflicts = None
    if settings is not None and settings["last_attempt_fingerprint"] == fp:
        try:
            conflicts = json.loads(settings["last_conflict_json"] or "null")
        except (TypeError, ValueError):
            conflicts = None

    plan = None
    plan_stale = False
    latest = _latest_plan(db)
    if latest is not None:
        if settings is not None and latest["fingerprint"] == fp:
            plan = _build_preview(db, latest, frames)
            if plan["blocks_stale"]:
                plan_stale = True
                plan = None
        else:
            plan_stale = True

    # 刚做过一次失败的排布尝试时，优先展示冲突区段，不再叠加「已过期」提示
    if conflicts is not None:
        plan_stale = False

    dims = sorted({(int(f["width"]), int(f["height"])) for f in frames})
    return {
        "frames": frame_views,
        "frame_count": len(frames),
        "crop": crop,
        "fingerprint": fp,
        "conflicts": conflicts,
        "plan": plan,
        "plan_stale": plan_stale,
        "has_stale_boxes": any(f["stale"] for f in frame_views),
        "has_boxes": any(f["box"] for f in frame_views),
        "has_cut_points": any(f["cut_after"] for f in frame_views),
        "dimension_mismatch": len(dims) > 1,
        "dimensions": [{"w": w, "h": h} for w, h in dims],
        "last_attempt_at": settings["last_attempt_at"] if settings else None,
    }


def crop_bytes(db, plan_id: str, frame_id: str) -> bytes | None:
    """按排布中的段裁窗裁出 PNG 字节；排布过期 / 段内画格已变时拒绝输出。"""
    from io import BytesIO

    from PIL import Image

    plan = db.execute("SELECT * FROM portrait_plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        return None
    frames = list_frames(db)
    ids = [f["id"] for f in frames]
    if frame_id not in ids:
        return None
    index = ids.index(frame_id)
    segments = json.loads(plan["segments_json"])
    segment = next((s for s in segments
                    if int(s["start"]) <= index <= int(s["end"])), None)
    if segment is None:
        return None
    # 快照指纹与当前镜头不符 => 排布过期
    if plan["fingerprint"] != fingerprint(db):
        raise RuntimeError("stale_plan")
    # 段内画格集合必须与排布时一致（防止调序后错用别段裁窗）
    saved_keys = segment.get("frame_keys") or []
    segment_ids = ids[int(segment["start"]):int(segment["end"]) + 1]
    if saved_keys and segment_ids != list(saved_keys):
        raise RuntimeError("stale_plan")
    image = Image.open(frames[index]["image_path"])
    box = (int(segment["x"]), int(segment["y"]),
           int(segment["x"]) + int(segment["w"]),
           int(segment["y"]) + int(segment["h"]))
    cropped = image.crop(box)
    buf = BytesIO()
    cropped.save(buf, format="PNG")
    return buf.getvalue()
