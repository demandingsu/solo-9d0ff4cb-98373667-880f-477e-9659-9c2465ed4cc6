#!/usr/bin/env python3
"""定格补拍台 · 端到端自测（不依赖 requests，PNG 用标准库生成）。

运行：
    PYTHONPATH=/tmp/pylibs python3 tests/selftest.py
（在装有 Flask/Pillow 的环境里直接 `python3 tests/selftest.py` 也可。）

覆盖：
  A 顺利流程：上传→调序→开单快照→位置挪动→逐格收齐门控→确认→一起替换→快照留存
  B 邻格换图冲突：查单实时标出、HTML 红框、确认 409、当前镜头一字节不变
  C 目标格被删：target_missing 冲突且拒绝替换
  D 边界单 + 调序：边界无邻格、位置互换仍核对通过
  E 持久化：同 DATA_DIR 重建应用（模拟容器重启）数据与订单仍在
  F 纯 HTML 表单流程：上传/开单/逐格上传/确认的 PRG 路径，以及冲突时 409 渲染
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import struct
import sys
import tempfile
import zlib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------------------
# 标准库生成合法 PNG（8-bit RGB，纯色 / 简单图案）
# ---------------------------------------------------------------------------

def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def make_png(width: int, height: int, rgb: tuple[int, int, int],
             pattern: str = "solid") -> bytes:
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0
        for x in range(width):
            r, g, b = rgb
            if pattern == "checker" and ((x // 8 + y // 8) % 2):
                r, g, b = min(255, r + 70), min(255, g + 70), min(255, b + 70)
            elif pattern == "gradient":
                r = (r + x * 3) % 256
                g = (g + y * 3) % 256
            raw += bytes((r & 255, g & 255, b & 255))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + _png_chunk(b"IEND", b""))


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------------------
# 测试小框架
# ---------------------------------------------------------------------------

class Report:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.failures: list[tuple[str, str]] = []

    def check(self, cond: bool, name: str, detail: str = "") -> None:
        if cond:
            self.passed += 1
            print(f"  ✅ {name}")
        else:
            self.failed += 1
            self.failures.append((name, detail))
            print(f"  ❌ {name}  | {detail}")

    def section(self, title: str) -> None:
        print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


def fresh_app(report: Report, prefix: str, secret: str = "selftest-secret"):
    data_dir = tempfile.mkdtemp(prefix=prefix)
    os.environ["DATA_DIR"] = data_dir
    if secret is None:
        os.environ.pop("SECRET_KEY", None)
    else:
        os.environ["SECRET_KEY"] = secret
    from app import create_app  # 延迟导入，确保 env 先生效
    app = create_app()
    return app, app.test_client(), data_dir


def upload_pngs(client, pngs: list[tuple[str, bytes]], url: str = "/api/frames",
                field: str = "images"):
    payload = {field: [(io.BytesIO(data), name) for name, data in pngs]}
    return client.post(url, data=payload, content_type="multipart/form-data")


def upload_one(client, url: str, name: str, data: bytes, field: str = "photo"):
    return client.post(url, data={field: (io.BytesIO(data), name)},
                       content_type="multipart/form-data")


def get_ids(client) -> list[str]:
    return [f["id"] for f in client.get("/api/state").get_json()["frames"]]


def ref_view(item: dict, role: str) -> dict:
    return next(r for r in item["refs"] if r["role"] == role)


def confirm_button_tag(html_text: str) -> str:
    m = re.search(r'<button[^>]*class="btn btn-confirm btn-large"[^>]*>',
                  html_text, re.S)
    return m.group(0) if m else ""


# ---------------------------------------------------------------------------
# 场景 A：完整顺利流程
# ---------------------------------------------------------------------------

def scenario_happy(rep: Report) -> None:
    rep.section("场景 A：开单快照 → 调序无妨 → 收齐门控 → 核对 → 整单一起替换")
    app, client, data_dir = fresh_app(rep, "pickup-a-")

    colors = [(220, 60, 60), (60, 200, 90), (60, 110, 230),
             (235, 200, 60), (170, 80, 220)]
    names = ["a-red.png", "b-green.png", "c-blue.png", "d-yellow.png", "e-purple.png"]
    originals = [make_png(64, 48, c) for c in colors]

    r = upload_pngs(client, list(zip(names, originals)))
    rep.check(r.status_code == 201, "一次上传 5 张 PNG → 201", f"status={r.status_code} body={r.data[:120]!r}")

    state = client.get("/api/state").get_json()
    ids = [f["id"] for f in state["frames"]]
    rep.check(len(ids) == 5, "当前镜头共 5 格", str(len(ids)))
    rep.check([f["position"] for f in state["frames"]] == [0, 1, 2, 3, 4],
              "画格位置初始为 0..4")
    rep.check(all(f["width"] == 64 and f["height"] == 48 for f in state["frames"]),
              "PNG 尺寸被正确解析")

    bad = client.post("/api/frames",
                       data={"images": [(io.BytesIO(b"this is not png"), "fake.png")]},
                       content_type="multipart/form-data")
    rep.check(bad.status_code == 400, "伪装成 PNG 的文本被拒 → 400", str(bad.status_code))

    r = client.post("/api/orders", json={"name": "自测顺利单", "frame_ids": []})
    rep.check(r.status_code == 400, "未勾选任何格开单 → 400", str(r.status_code))

    r = client.post("/api/orders", json={"name": "自测顺利单",
                                        "frame_ids": [ids[1], ids[2], ids[3]]})
    rep.check(r.status_code == 201, "勾选 B/C/D 开补拍单 → 201", f"status={r.status_code}")
    detail = r.get_json()
    oid = detail["order"]["id"]
    ev = detail["evaluation"]
    rep.check(detail["order"]["status"] == "open", "新单状态为 open")
    rep.check(ev["item_count"] == 3, "订单含 3 个目标条目", str(ev["item_count"]))
    items = ev["items"]

    rep.check(ref_view(items[0], "prev")["ref_frame_id"] == ids[0]
             and ref_view(items[0], "next")["ref_frame_id"] == ids[2],
             "B 的紧邻前后格快照指向 A、C")
    rep.check(ref_view(items[1], "prev")["ref_frame_id"] == ids[1]
             and ref_view(items[1], "next")["ref_frame_id"] == ids[3],
             "C 的紧邻前后格快照指向 B、D")
    rep.check(ref_view(items[2], "prev")["ref_frame_id"] == ids[2]
             and ref_view(items[2], "next")["ref_frame_id"] == ids[4],
             "D 的紧邻前后格快照指向 C、E")

    # 留存照片字节与开单时一致
    rep.check(client.get(items[0]["target_snapshot_url"]).data == originals[1],
              "B 目标快照字节 == 开单时 B 原图")
    rep.check(client.get(ref_view(items[0], "prev")["snapshot_url"]).data == originals[0],
              "前邻 A 快照字节 == A 原图")
    rep.check(client.get(ref_view(items[2], "next")["snapshot_url"]).data == originals[4],
              "后邻 E 快照字节 == E 原图")

    # 开单后剪辑师大幅调序：[A, D, B, C, E]，身份与照片均未变
    new_order = [ids[0], ids[3], ids[1], ids[2], ids[4]]
    r = client.post("/api/frames/reorder", json={"ids": new_order})
    rep.check(r.status_code == 200 and [f["id"] for f in r.get_json()["frames"]] == new_order,
              "拖拽调序接口按新顺序保存")
    detail2 = client.get(f"/api/orders/{oid}").get_json()
    ev2 = detail2["evaluation"]
    rep.check(not ev2["has_conflicts"], "调序后整单核对仍无冲突（位置挪动无妨）",
              str([c["message"] for c in ev2["conflicts"]]))
    rep.check(all(it["target_status"] == "ok" for it in ev2["items"]),
              "调序后三个目标均判定原格未换")
    rep.check(all(r["status"] == "ok" for it in ev2["items"] for r in it["refs"]
                  if not r["boundary"]),
              "调序后全部邻格仍判定对得上（不看角色/位置）")

    # 相邻移动（页面 ← → 按钮走同一服务函数），验证两阶段 position 写入
    r = client.post(f"/api/frames/{ids[1]}/move", json={"dir": -1})
    moved = [f["id"] for f in r.get_json()["frames"]]
    rep.check(r.status_code == 200 and moved == [ids[0], ids[1], ids[3], ids[2], ids[4]],
              "move 左移一格与相邻格交换", str(moved))
    r = client.post(f"/api/frames/{ids[1]}/move", json={"dir": 1})
    moved_back = [f["id"] for f in r.get_json()["frames"]]
    rep.check(moved_back == new_order, "move 右移一格恢复调序后的顺序", str(moved_back))

    # 补拍照：先只传第 1 格，确认必须被门控
    reshoots = [make_png(64, 48, (10, 250, 250), "gradient"),
                make_png(64, 48, (250, 10, 250), "checker"),
                make_png(64, 48, (250, 250, 10), "checker")]
    iid0 = items[0]["id"]
    r = upload_one(client, f"/api/orders/{oid}/items/{iid0}/upload", "b-reshoot.png", reshoots[0])
    rep.check(r.status_code == 200, "第 1 格补拍照上传成功")
    r = client.post(f"/api/orders/{oid}/confirm")
    body = r.get_json()
    rep.check(r.status_code == 400 and body["code"] == "not_ready"
              and len(body["missing"]) == 2,
              "只收 1/3 时确认被拒（not_ready，缺 2 格）", f"status={r.status_code} body={body}")

    # 未收齐时 HTML 确认按钮带 disabled
    page = client.get(f"/orders/{oid}").get_data(as_text=True)
    btn_tag = confirm_button_tag(page)
    rep.check(bool(btn_tag) and "disabled" in btn_tag,
              "未收齐时确认按钮渲染为 disabled", btn_tag[:200])

    # 接片前预览当前剪辑：B 仍是原图
    rep.check(client.get(f"/media/frame/{ids[1]}").data == originals[1],
              "确认前当前镜头中 B 仍是原照片（预览的是当前剪辑）")
    home = client.get("/")
    rep.check(home.status_code == 200 and "单镜头补拍页" in home.get_data(as_text=True),
              "镜头页 200 且含标题")
    rep.check(b'"url": "/media/frame/' in home.data or "/media/frame/" in home.get_data(as_text=True),
              "镜头页嵌入播放器画格数据")

    # 收齐剩余两格
    for k in (1, 2):
        iid = items[k]["id"]
        r = upload_one(client, f"/api/orders/{oid}/items/{iid}/upload",
                      f"target-{k}.png", reshoots[k])
        rep.check(r.status_code == 200, f"第 {k + 1} 格补拍照上传成功")

    detail3 = client.get(f"/api/orders/{oid}").get_json()
    rep.check(detail3["evaluation"]["all_uploaded"], "三格补拍照收齐")
    page2 = client.get(f"/orders/{oid}").get_data(as_text=True)
    btn_tag2 = confirm_button_tag(page2)
    rep.check(bool(btn_tag2) and "disabled" not in btn_tag2,
              "收齐后确认按钮可用（无 disabled）", btn_tag2[:200])
    rep.check(client.get(f"/media/item/{iid0}/reshoot").data == reshoots[0],
              "补拍照媒体路由可读取已上传照片")
    rep.check(client.get(f"/media/item/{items[1]['id']}/reshoot").status_code == 200,
              "其余补拍照可读取")

    # 正式确认
    r = client.post(f"/api/orders/{oid}/confirm")
    body = r.get_json()
    rep.check(r.status_code == 200 and body.get("ok") is True
              and len(body["applied"]) == 3,
              "确认 → 200，3 个目标一起替换", f"status={r.status_code} body={body}")

    # 替换结果：B/C/D 变为补拍照，A/E 原样
    for k, frame_idx in enumerate((1, 2, 3)):
        got = client.get(f"/media/frame/{ids[frame_idx]}").data
        rep.check(got == reshoots[k],
                   f"目标 {names[frame_idx]} 已替换为第 {k + 1} 张补拍照")
    rep.check(client.get(f"/media/frame/{ids[0]}").data == originals[0], "邻格 A 保持原照片")
    rep.check(client.get(f"/media/frame/{ids[4]}").data == originals[4], "邻格 E 保持原照片")

    state_after = client.get("/api/state").get_json()
    sha_by_id = {f["id"]: f["sha256"] for f in state_after["frames"]}
    rep.check(sha_by_id[ids[1]] == sha(reshoots[0])
              and sha_by_id[ids[2]] == sha(reshoots[1])
              and sha_by_id[ids[3]] == sha(reshoots[2]),
              "数据库中三个目标哈希更新为补拍照哈希")
    rep.check(sha_by_id[ids[0]] == sha(originals[0])
              and sha_by_id[ids[4]] == sha(originals[4]),
              "数据库中邻格哈希未变")

    # 开单快照仍保留换图前的原格照片
    rep.check(client.get(items[0]["target_snapshot_url"]).data == originals[1],
              "确认后开单目标快照仍是换图前原照片")
    rep.check(client.get(ref_view(items[1], "prev")["snapshot_url"]).data == originals[1],
              "邻格快照（C 的前邻 B）保留的是原 B")

    done = client.get(f"/api/orders/{oid}").get_json()
    rep.check(done["order"]["status"] == "confirmed" and done["order"]["confirmed_at"],
              "订单状态 confirmed 且有确认时间")
    page3 = client.get(f"/orders/{oid}").get_data(as_text=True)
    rep.check("已完成接片" in page3 and "已替换" in page3, "详情页展示已接片状态")
    list_page = client.get("/orders").get_data(as_text=True)
    rep.check("自测顺利单" in list_page and "已确认接片" in list_page,
              "补拍单列表展示该单已确认")

    r = client.post(f"/api/orders/{oid}/confirm")
    rep.check(r.status_code == 409 and r.get_json()["code"] == "already_confirmed",
              "重复确认被拒（already_confirmed → 409）")


# ---------------------------------------------------------------------------
# 场景 B：邻格换图冲突（API + HTML 确认路径）
# ---------------------------------------------------------------------------

def scenario_conflict(rep: Report) -> None:
    rep.section("场景 B：查单标出邻格换图冲突；确认失败且当前镜头保持原样")
    app, client, _ = fresh_app(rep, "pickup-b-")
    colors = [(200, 40, 40), (40, 180, 80), (40, 90, 220), (230, 200, 50)]
    pngs = [make_png(48, 48, c, "checker") for c in colors]
    names = ["a.png", "b.png", "c.png", "d.png"]
    upload_pngs(client, list(zip(names, pngs)))
    ids = get_ids(client)

    r = client.post("/api/orders", json={"name": "冲突单-邻格换图", "frame_ids": [ids[1]]})
    detail = r.get_json()
    oid = detail["order"]["id"]
    item = detail["evaluation"]["items"][0]
    iid = item["id"]
    rep.check(ref_view(item, "prev")["ref_frame_id"] == ids[0]
              and ref_view(item, "next")["ref_frame_id"] == ids[2],
              "B 单记录前 A 后 C")

    reshoot_b = make_png(48, 48, (1, 2, 3), "gradient")
    upload_one(client, f"/api/orders/{oid}/items/{iid}/upload", "b-new.png", reshoot_b)

    # 剪辑师在查单前后把后邻 C 换成了另一张 PNG（同 frame id，哈希变）
    new_c = make_png(48, 48, (9, 9, 9), "checker")
    r = client.post(f"/api/frames/{ids[2]}/replace",
                    data={"image": (io.BytesIO(new_c), "c-replaced.png")},
                    content_type="multipart/form-data")
    rep.check(r.status_code == 200, "剪辑师更换 C 格照片成功")

    before = {f["id"]: f["sha256"] for f in client.get("/api/state").get_json()["frames"]}

    checked = client.get(f"/api/orders/{oid}").get_json()["evaluation"]
    codes = [c["code"] for c in checked["conflicts"]]
    rep.check("ref_changed" in codes, "实时核对给出 ref_changed", str(codes))
    msg = checked["conflicts"][0]["message"]
    rep.check("后格" in msg and "对不上" in msg, "冲突文案指出紧邻后格对不上", msg)
    ref_next = ref_view(checked["items"][0], "next")
    rep.check(ref_next["status"] == "changed" and ref_next["current_url"] is not None,
              "后邻视图状态 changed 且给出当前图 URL")

    html = client.get(f"/orders/{oid}").get_data(as_text=True)
    rep.check("与当前镜头对不上的参考" in html, "查单页渲染冲突总览标题")
    rep.check("ref-card mismatch" in html, "对不上的邻格卡片带 mismatch 红框 class")
    rep.check("对不上：照片已换" in html, "页面标出「对不上：照片已换」")

    # API 确认 → 409
    r = client.post(f"/api/orders/{oid}/confirm")
    body = r.get_json()
    rep.check(r.status_code == 409 and body["code"] == "conflict"
              and len(body["conflicts"]) == 1,
              "API 确认返回 409 conflict 且整单仅 1 处冲突", f"status={r.status_code}")

    # HTML 表单确认 → 409 并渲染冲突报告
    r = client.post(f"/orders/{oid}/confirm")
    rep.check(r.status_code == 409, "HTML 确认表单冲突时返回 409", str(r.status_code))
    html_conf = r.get_data(as_text=True)
    rep.check("确认未执行：整单核对发现 1 处冲突，当前镜头保持原样" in html_conf,
              "冲突页明确提示当前镜头保持原样")

    # 关键：当前镜头所有哈希与确认前完全一致；B 的补拍照没有被应用
    after = {f["id"]: f["sha256"] for f in client.get("/api/state").get_json()["frames"]}
    rep.check(before == after, "失败确认未改动任何画格（哈希前后一致）")
    rep.check(client.get(f"/media/frame/{ids[1]}").data == pngs[1],
              "目标 B 仍是开单原照片，补拍照未替换")
    rep.check(client.get(f"/media/frame/{ids[2]}").data == new_c,
              "后邻 C 保持剪辑师换入的当前照片（确认不回滚也不替换）")

    still_open = client.get(f"/api/orders/{oid}").get_json()
    rep.check(still_open["order"]["status"] == "open"
              and still_open["evaluation"]["uploaded_count"] == 1,
              "冲突单仍为 open，已上传补拍照保留")


# ---------------------------------------------------------------------------
# 场景 C：目标格被删除
# ---------------------------------------------------------------------------

def scenario_target_deleted(rep: Report) -> None:
    rep.section("场景 C：目标格被删除 → target_missing，整单拒绝替换")
    app, client, _ = fresh_app(rep, "pickup-c-")
    pngs = [make_png(40, 40, c) for c in [(10, 100, 200), (200, 100, 10), (20, 160, 90)]]
    upload_pngs(client, list(zip(["a.png", "b.png", "c.png"], pngs)))
    ids = get_ids(client)

    oid = client.post("/api/orders", json={"name": "目标被删单", "frame_ids": [ids[1]]}).get_json()["order"]["id"]
    item = client.get(f"/api/orders/{oid}").get_json()["evaluation"]["items"][0]
    upload_one(client, f"/api/orders/{oid}/items/{item['id']}/upload",
               "b-r.png", make_png(40, 40, (7, 7, 7)))

    r = client.delete(f"/api/frames/{ids[1]}")
    rep.check(r.status_code == 200, "删除目标格 → 200")
    remaining = get_ids(client)
    rep.check(ids[1] not in remaining and len(remaining) == 2, "镜头剩 2 格并重排")

    checked = client.get(f"/api/orders/{oid}").get_json()["evaluation"]
    codes = [c["code"] for c in checked["conflicts"]]
    rep.check("target_missing" in codes, "核对给出 target_missing", str(codes))

    r = client.post(f"/api/orders/{oid}/confirm")
    rep.check(r.status_code == 409 and r.get_json()["code"] == "conflict",
              "删除目标后确认 → 409")
    rep.check(client.get(f"/media/frame/{ids[0]}").data == pngs[0]
              and client.get(f"/media/frame/{ids[2]}").data == pngs[2],
              "其余画格照片不受影响")


# ---------------------------------------------------------------------------
# 场景 D：边界格 + 位置互换
# ---------------------------------------------------------------------------

def scenario_boundary_reorder(rep: Report) -> None:
    rep.section("场景 D：开单时目标在镜头首格（无前邻）；之后位置挪到末尾仍通过")
    app, client, _ = fresh_app(rep, "pickup-d-")
    a = make_png(56, 40, (12, 12, 12), "gradient")
    b = make_png(56, 40, (240, 240, 240), "checker")
    upload_pngs(client, [("a-first.png", a), ("b-second.png", b)])
    ids = get_ids(client)

    detail = client.post("/api/orders", json={"name": "边界单", "frame_ids": [ids[0]]}).get_json()
    oid = detail["order"]["id"]
    item = detail["evaluation"]["items"][0]
    prev_ref = ref_view(item, "prev")
    next_ref = ref_view(item, "next")
    rep.check(prev_ref["boundary"] is True and prev_ref["snapshot_url"] is None,
              "首格目标的前邻记录为边界（无快照）")
    rep.check(next_ref["ref_frame_id"] == ids[1] and next_ref["snapshot_url"] is not None,
              "后邻 B 有快照")

    ra = make_png(56, 40, (0, 200, 200))
    upload_one(client, f"/api/orders/{oid}/items/{item['id']}/upload", "a-reshoot.png", ra)

    r = client.post("/api/frames/reorder", json={"ids": [ids[1], ids[0]]})
    rep.check(r.status_code == 200, "交换两格顺序")

    checked = client.get(f"/api/orders/{oid}").get_json()["evaluation"]
    rep.check(not checked["has_conflicts"], "互换位置后核对通过（位置挪动无妨）",
              str([c["message"] for c in checked["conflicts"]]))
    r = client.post(f"/api/orders/{oid}/confirm")
    rep.check(r.status_code == 200 and r.get_json()["ok"], "边界单调序后确认成功")
    rep.check(client.get(f"/media/frame/{ids[0]}").data == ra, "首格 A 被补拍照替换")
    rep.check(client.get(f"/media/frame/{ids[1]}").data == b, "原后邻 B 保持原样")


# ---------------------------------------------------------------------------
# 场景 E：持久化 / 重启
# ---------------------------------------------------------------------------

def scenario_persistence(rep: Report) -> None:
    rep.section("场景 E：同一 DATA_DIR 重建应用（模拟 docker 容器重启）")
    data_dir = tempfile.mkdtemp(prefix="pickup-e-")
    os.environ["DATA_DIR"] = data_dir
    os.environ.pop("SECRET_KEY", None)
    from app import create_app

    app1 = create_app()
    c1 = app1.test_client()
    pngs = [make_png(32, 32, (100, 100, 200)), make_png(32, 32, (200, 100, 100))]
    upload_pngs(c1, [("p1.png", pngs[0]), ("p2.png", pngs[1])])
    ids = get_ids(c1)
    oid = c1.post("/api/orders", json={"name": "持久化单", "frame_ids": [ids[0]]}).get_json()["order"]["id"]
    iid = c1.get(f"/api/orders/{oid}").get_json()["evaluation"]["items"][0]["id"]
    rshot = make_png(32, 32, (1, 255, 128))
    upload_one(c1, f"/api/orders/{oid}/items/{iid}/upload", "r.png", rshot)

    rep.check(Path(data_dir, "secret_key").exists(), "首次启动自动生成并持久化 SECRET_KEY")
    rep.check(Path(data_dir, "app.db").exists(), "SQLite 数据库文件已落盘")
    rep.check(Path(data_dir, "images", "orders", oid).exists(), "补拍单快照目录已落盘")

    # 模拟重启：新建 app（新连接、读同一数据卷）
    app2 = create_app()
    c2 = app2.test_client()
    state = c2.get("/api/state").get_json()
    rep.check(len(state["frames"]) == 2, "重启后画格仍在")
    rep.check(state["frames"][0]["sha256"] == sha(pngs[0]), "重启后图片哈希一致")
    detail = c2.get(f"/api/orders/{oid}").get_json()
    rep.check(detail["order"]["name"] == "持久化单"
              and detail["evaluation"]["uploaded_count"] == 1,
              "重启后补拍单与已上传补拍照仍在")
    r = c2.post(f"/api/orders/{oid}/confirm")
    rep.check(r.status_code == 200 and r.get_json()["ok"], "重启后仍可完成确认替换")
    rep.check(c2.get(f"/media/frame/{ids[0]}").data == rshot, "重启后确认的替换真实落盘")


# ---------------------------------------------------------------------------
# 场景 F：纯 HTML 表单流程 + 静态资源 + 健康检查
# ---------------------------------------------------------------------------

def scenario_html_flow(rep: Report) -> None:
    rep.section("场景 F：HTML 表单全流程（PRG）、静态资源、健康检查")
    app, client, _ = fresh_app(rep, "pickup-f-")

    hz = client.get("/healthz")
    rep.check(hz.status_code == 200 and hz.get_json()["ok"] is True, "/healthz 健康检查 200")

    css = client.get("/static/app.css")
    js = client.get("/static/app.js")
    rep.check(css.status_code == 200 and b"frame-card" in css.data, "CSS 静态资源可访问")
    rep.check(js.status_code == 200 and b"shot-player" in js.data, "JS 静态资源可访问")

    p1, p2 = make_png(80, 60, (30, 30, 30), "gradient"), make_png(80, 60, (200, 120, 30), "checker")
    r = client.post("/frames/add",
                    data={"images": [(io.BytesIO(p1), "h1.png"), (io.BytesIO(p2), "h2.png")]},
                    content_type="multipart/form-data", follow_redirects=True)
    rep.check(r.status_code == 200 and "已上传 2 张".encode() in r.data,
              "HTML 上传表单提交后重定向回镜头页并显示成功 flash")
    ids = get_ids(client)

    r = client.post(f"/frames/{ids[0]}/move", data={"dir": "right"},
                    follow_redirects=True)
    rep.check(r.status_code == 200, "HTML 移动表单提交后回到镜头页")
    rep.check(get_ids(client) == [ids[1], ids[0]], "HTML ← → 按钮实际交换了顺序")

    r = client.post("/orders/create",
                    data={"name": "表单流程单", "frame_ids": [ids[0], ids[1]]},
                    follow_redirects=True)
    text = r.get_data(as_text=True)
    rep.check(r.status_code == 200 and "表单流程单" in text and "逐格补拍" in text,
              "HTML 开单表单 → 补拍单详情页")
    oid = client.get("/api/orders").get_json()["orders"][0]["id"]
    items = client.get(f"/api/orders/{oid}").get_json()["evaluation"]["items"]

    for k, it in enumerate(items):
        rp = make_png(80, 60, (10 + k * 50, 200 - k * 40, 200), "gradient")
        r = client.post(f"/orders/{oid}/items/{it['id']}/upload",
                        data={"photo": (io.BytesIO(rp), f"html-r{k}.png")},
                        content_type="multipart/form-data", follow_redirects=True)
        rep.check(r.status_code == 200 and "补拍照片已上传".encode() in r.data,
                  f"HTML 第 {k + 1} 格补拍照上传 → 详情页 flash")

    r = client.post(f"/orders/{oid}/confirm", follow_redirects=True)
    rep.check(r.status_code == 200 and "整单核对通过".encode() in r.data,
              "HTML 确认表单 → 重定向详情页并提示核对通过")
    rep.check(client.get(f"/api/orders/{oid}").get_json()["order"]["status"] == "confirmed",
              "HTML 流程后订单已确认")
    rep.check(client.get(f"/media/frame/{ids[0]}").data != p1, "HTML 流程确认后目标图已更新")

    # 404 页面
    r404 = client.get("/orders/o_does_not_exist")
    rep.check(r404.status_code == 404 and "页面或图片不存在".encode() in r404.data,
              "未知订单返回友好 404 页")
    rmedia = client.get("/media/item/i_nope/reshoot")
    rep.check(rmedia.status_code == 404, "不存在的补拍照媒体 → 404")


# ---------------------------------------------------------------------------
# 场景 G：竖屏取景（裁窗、主体框、切点、最少换构图、冲突区段、过期重排）
# ---------------------------------------------------------------------------

def _png_with_marks(width: int, height: int, marks: list[tuple[int, int]],
                    base: tuple[int, int, int] = (30, 30, 30)) -> bytes:
    """生成一张在指定像素涂成亮色的 PNG，用于核对裁窗是否真的包住主体。"""
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            if any(abs(x - mx) <= 1 and abs(y - my) <= 1 for mx, my in marks):
                raw += bytes((255, 40, 40))
            else:
                raw += bytes(base)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + _png_chunk(b"IEND", b""))


def _crop_pixels(data: bytes) -> tuple[int, int, bytes]:
    """用 Pillow 读取 PNG 的 RGB 原始像素（测试端独立校验裁窗）。"""
    from PIL import Image
    image = Image.open(io.BytesIO(data)).convert("RGB")
    return image.width, image.height, image.tobytes()


def _portrait_setup(client, crop_w, crop_h, frames: list[dict]) -> None:
    payload = {"crop_w": crop_w, "crop_h": crop_h, "frames": frames}
    r = client.post("/api/portrait/settings", json=payload)
    assert r.status_code == 200, r.get_data(as_text=True)


def _crop_fits(crop: dict, box: dict | None, width: int, height: int) -> bool:
    if crop["x"] < 0 or crop["y"] < 0:
        return False
    if crop["x"] + crop["w"] > width or crop["y"] + crop["h"] > height:
        return False
    if box is None:
        return True
    return (crop["x"] <= box["x"] and crop["y"] <= box["y"]
            and box["x"] + box["w"] <= crop["x"] + crop["w"]
            and box["y"] + box["h"] <= crop["y"] + crop["h"])


def scenario_portrait(rep: Report) -> None:
    rep.section("场景 G：竖屏取景（最少换构图 / 裁窗约束 / 冲突 / 过期重排）")
    app, client, _ = fresh_app(rep, "pickup-g-")
    W, H = 240, 320
    # 第 1–2 格主体在左上，第 3–4 格在右下，第 5–6 格回左上。
    # 裁窗 120×160：左上一组与右下一组无法共用同一裁窗。
    boxes = [
        {"x": 20, "y": 20, "w": 16, "h": 16},      # 0 左上
        {"x": 40, "y": 40, "w": 16, "h": 16},      # 1 左上
        {"x": 200, "y": 290, "w": 16, "h": 16},    # 2 右下
        {"x": 180, "y": 270, "w": 16, "h": 16},    # 3 右下
        {"x": 30, "y": 30, "w": 16, "h": 16},      # 4 左上
        {"x": 50, "y": 50, "w": 16, "h": 16},      # 5 左上
    ]
    marks = [(b["x"] + 2, b["y"] + 2) for b in boxes]
    pngs = [_png_with_marks(W, H, [m], (20 + i * 10, 20, 30))
            for i, m in enumerate(marks)]
    upload_pngs(client, [(f"p{i}.png", d) for i, d in enumerate(pngs)])
    ids = get_ids(client)
    rep.check(len(ids) == 6, "竖屏取景：6 张 240×320 PNG 上传成功")

    st = client.get("/api/portrait").get_json()
    rep.check(st["frame_count"] == 6 and st["crop"] is None,
              "初始状态：有画格、尚未设置裁窗")
    page_resp = client.get("/portrait")
    page = page_resp.get_data(as_text=True)
    rep.check(page_resp.status_code == 200 and "竖屏取景" in page and "固定裁窗" in page,
              "竖屏取景页可打开并含裁窗输入")

    # ---- 输入校验 ----
    r = client.post("/api/portrait/solve")
    rep.check(r.status_code == 400, "未填裁窗直接排布 → 400", str(r.status_code))
    _portrait_setup(client, 400, 400, [])
    r = client.post("/api/portrait/solve")
    body = r.get_json()
    rep.check(r.status_code == 409 and any(c["code"] == "crop_exceeds_frame"
                                          for c in body["conflicts"]),
              "裁窗超出原图 → 冲突 crop_exceeds_frame",
              str([c["code"] for c in body["conflicts"]]))
    r = client.post("/api/portrait/settings", json={
        "crop_w": 120, "crop_h": 160,
        "frames": [{"id": ids[0], "box": {"x": 200, "y": 10, "w": 100, "h": 50}}],
    })
    rep.check(r.status_code == 400, "主体框超出原图 → 400", str(r.status_code))
    r = client.post("/api/portrait/settings", json={
        "crop_w": "abc", "crop_h": 160,
    })
    rep.check(r.status_code == 400, "非整数裁窗 → 400", str(r.status_code))

    # ---- 切点只在第 2 格之后（index 1）：无法排开 ----
    _portrait_setup(client, 120, 160, [
        {"id": ids[i], "box": boxes[i], "cut_after": (i == 1)}
        for i in range(6)
    ])
    st = client.get("/api/portrait").get_json()
    rep.check(st["crop"] == {"w": 120, "h": 160}, "裁窗 120×160 已保存")
    rep.check(all(f["box"] == boxes[i] for i, f in enumerate(st["frames"])),
              "6 个主体框按画格 ID 保存")

    r = client.post("/api/portrait/solve")
    body = r.get_json()
    rep.check(r.status_code == 409 and body["ok"] is False,
              "切点不足时排不开 → 409", str(r.status_code))
    codes = [c["code"] for c in body["conflicts"]]
    rep.check("no_allowed_cut" in codes, "冲突区段给出 no_allowed_cut", str(codes))
    conflict = next(c for c in body["conflicts"] if c["code"] == "no_allowed_cut")
    rep.check(conflict["start"] == 2 and conflict["end"] == 5,
              "冲突区段为第 3–6 格（0 基 2–5）",
              f"start={conflict['start']} end={conflict['end']}")
    rep.check(conflict["frames"][0]["index"] == 3
              and conflict["frames"][-1]["index"] == 6,
              "冲突区段标出具体画格序号 3–6")
    page = client.get("/portrait").get_data(as_text=True)
    rep.check("排不开" in page and "冲突区段" in page and "no_allowed_cut" in page,
              "页面展示冲突区段与原因")

    # ---- 增加切点：index 1、3（4 备用）→ 三段：(0–1)(2–3)(4–5)，换构图 2 次 ----
    _portrait_setup(client, 120, 160, [
        {"id": ids[i], "box": boxes[i], "cut_after": i in (1, 3, 4)}
        for i in range(6)
    ])
    r = client.post("/api/portrait/solve")
    body = r.get_json()
    rep.check(r.status_code == 200 and body["ok"] is True,
              "补充切点后排布成功", f"{r.status_code} {body.get('conflicts')}")
    rep.check(body["cut_count"] == 2, "换构图次数为 2（最少）", str(body["cut_count"]))
    segs = body["segments"]
    rep.check([(s["start"], s["end"]) for s in segs] == [(0, 1), (2, 3), (4, 5)],
              "分段为 0–1 / 2–3 / 4–5（0 基）", str([(s['start'], s['end']) for s in segs]))

    state = client.get("/api/portrait").get_json()
    plan = state["plan"]
    rep.check(plan is not None and plan["cut_count"] == 2, "状态接口返回排布结果")
    fit_ok = True
    detail = []
    for seg in plan["segments"]:
        if not _crop_fits(seg["crop"], None, W, H):
            fit_ok = False
            detail.append(f"段{seg['number']}裁窗越界")
        for f in seg["frames"]:
            if not _crop_fits(seg["crop"], boxes[f["index"] - 1], W, H):
                fit_ok = False
                detail.append(f"段{seg['number']}未包住第{f['index']}格")
    rep.check(fit_ok, "每段裁窗完全在原图内且包住段内全部主体框", "; ".join(detail))
    crops = [(s["crop"]["x"], s["crop"]["y"], s["crop"]["w"], s["crop"]["h"])
             for s in plan["segments"]]
    rep.check(len(set(crops)) == 3, "三段各用各的固定裁窗（段内共用）")
    rep.check(all(s["crop"]["w"] == 120 and s["crop"]["h"] == 160
                  for s in plan["segments"]), "所有段裁窗宽高均为设置的 120×160")

    # ---- 裁后画面预览：尺寸正确 + 主体像素被保留 ----
    seg0 = plan["segments"][0]
    frame0 = seg0["frames"][0]
    media = client.get(frame0["crop_url"])
    rep.check(media.status_code == 200 and media.mimetype == "image/png",
              "裁后画面媒体路由 → PNG", str(media.status_code))
    cw, ch_, pixels = _crop_pixels(media.data)
    rep.check((cw, ch_) == (120, 160), "裁后画面尺寸 == 裁窗 120×160", f"{cw}x{ch_}")
    b = boxes[0]
    cx = b["x"] + 2 - seg0["crop"]["x"]
    cy = b["y"] + 2 - seg0["crop"]["y"]
    idx = (cy * cw + cx) * 3
    rep.check(tuple(pixels[idx:idx + 3]) == (255, 40, 40),
              "裁后画面在主体位置保留主体像素", str(tuple(pixels[idx:idx + 3])))
    # 段 2 的裁窗应装在右下；验证右下的主体也在裁后画面中
    seg1 = plan["segments"][1]
    media1 = client.get(seg1["frames"][0]["crop_url"])
    cw1, ch1, pix1 = _crop_pixels(media1.data)
    b2 = boxes[2]
    cx2 = b2["x"] + 2 - seg1["crop"]["x"]
    cy2 = b2["y"] + 2 - seg1["crop"]["y"]
    idx2 = (cy2 * cw1 + cx2) * 3
    rep.check(tuple(pix1[idx2:idx2 + 3]) == (255, 40, 40),
              "第二段裁窗包含其右下主体像素", str(tuple(pix1[idx2:idx2 + 3])))
    page = client.get("/portrait").get_data(as_text=True)
    rep.check("切点：第 2 格之后换构图" in page
              and "切点：第 4 格之后换构图" in page
              and "切点：第 6 格之后" not in page,
              "页面标出切点且末尾段后不标切点")
    rep.check("/media/portrait/" in page, "页面嵌入裁后画面预览")

    # ---- 调序：主体框与切点跟着原画格走；提示重排；重排后才恢复预览 ----
    before = {f["id"]: (f["box"], f["cut_after"]) for f in state["frames"]}
    swapped = [ids[1], ids[2], ids[3], ids[4], ids[5], ids[0]]
    r = client.post("/api/frames/reorder", json={"ids": swapped})
    rep.check(r.status_code == 200, "调序成功")
    st2 = client.get("/api/portrait").get_json()
    after = {f["id"]: (f["box"], f["cut_after"]) for f in st2["frames"]}
    rep.check(before == after, "调序后主体框与切点跟随原画格（ID 不变）")
    rep.check(st2["plan"] is None and st2["plan_stale"] is True,
              "镜头已改动：排布过期并提示重排")
    page = client.get("/portrait").get_data(as_text=True)
    rep.check("排布已过期" in page and "重新排布" in page, "页面出现「排布已过期，请重排」提示")
    stale_media = client.get(frame0["crop_url"])
    rep.check(stale_media.status_code == 409,
              "排布过期时裁切预览被关闭（409）", str(stale_media.status_code))
    r = client.post("/portrait/solve", data={"use_saved": "1"})
    rep.check(r.status_code == 302, "按已保存设置重排 → 重定向")
    st3 = client.get("/api/portrait").get_json()
    rep.check(st3["plan"] is not None and st3["plan_stale"] is False,
              "重排成功后才恢复裁切预览")
    fresh = client.get(st3["plan"]["segments"][0]["frames"][0]["crop_url"])
    rep.check(fresh.status_code == 200, "重排后裁切预览可打开", str(fresh.status_code))

    # ---- 带框画格换图后必须重新确认主体框 ----
    new_png = _png_with_marks(W, H, [(200, 300)], (90, 10, 10))
    r = client.post(f"/api/frames/{ids[4]}/replace",
                    data={"image": (io.BytesIO(new_png), "p4-new.png")},
                    content_type="multipart/form-data")
    rep.check(r.status_code == 200, "换图成功")
    st4 = client.get("/api/portrait").get_json()
    rep.check(st4["has_stale_boxes"] is True
              and next(f for f in st4["frames"] if f["id"] == ids[4])["stale"] is True,
              "带框画格换图后标记为待重新确认主体框")
    rep.check(st4["plan_stale"] is True, "换图后旧排布同样视为过期")
    r = client.post("/api/portrait/solve")
    body = r.get_json()
    rep.check(r.status_code == 409 and any(c["code"] == "subject_stale"
                                          for c in body["conflicts"]),
              "未重新确认主体框时排布被拦下（subject_stale）", str(r.status_code))
    page = client.get("/portrait").get_data(as_text=True)
    rep.check("重新确认主体框" in page and "换图后必须确认" in page,
              "页面给出重新确认主体框入口")
    _portrait_setup(client, 120, 160, [{"id": ids[4], "reconfirm": True}])
    st5 = client.get("/api/portrait").get_json()
    rep.check(st5["has_stale_boxes"] is False, "勾选重新确认后 stale 清除")
    r = client.post("/api/portrait/solve")
    rep.check(r.status_code == 200 and r.get_json()["ok"] is True,
              "重新确认后可再次排布成功",
              f"{r.status_code} {r.get_json().get('conflicts')}")

    # ---- HTML 表单全流程 ----
    page = client.get("/portrait").get_data(as_text=True)
    rep.check('name="crop_w"' in page and ('name="cut_after_' + ids[0] + '"') in page,
              "HTML 表单含裁窗与逐格切点字段")
    order_now = [f["id"] for f in client.get("/api/portrait").get_json()["frames"]]
    form = {"crop_w": "100", "crop_h": "140"}
    for fid in order_now:
        b = boxes[ids.index(fid)]
        # 第 4 格换过图但仍用原框：HTML 表单需要勾「重新确认主体框」
        form[f"box_x_{fid}"] = str(b["x"])
        form[f"box_y_{fid}"] = str(b["y"])
        form[f"box_w_{fid}"] = str(b["w"])
        form[f"box_h_{fid}"] = str(b["h"])
        if fid == ids[4]:
            form[f"reconfirm_{fid}"] = "1"
    form[f"cut_after_{order_now[1]}"] = "1"
    form[f"cut_after_{order_now[3]}"] = "1"
    r = client.post("/portrait/settings", data=form, follow_redirects=True)
    text = r.get_data(as_text=True)
    rep.check(r.status_code == 200 and "竖屏取景设置已保存" in text,
              "HTML 保存设置表单 → flash 成功")
    st6 = client.get("/api/portrait").get_json()
    rep.check(st6["crop"] == {"w": 100, "h": 140}, "HTML 表单保存的裁窗生效")
    rep.check(next(f for f in st6["frames"] if f["id"] == order_now[1])["cut_after"]
              is True, "HTML 表单保存的切点生效")
    r = client.post("/portrait/solve", data=form, follow_redirects=True)
    rep.check(r.status_code == 200, "HTML 保存并排布 → 页面刷新", str(r.status_code))
    st7 = client.get("/api/portrait").get_json()
    rep.check(st7["plan"] is not None or st7["conflicts"] is not None,
              "HTML 排布后页面状态有结果（成功或冲突区段）")

    # ---- 尺寸不一致 ----
    upload_pngs(client, [("odd.png", make_png(50, 50, (5, 5, 5)))])
    st8 = client.get("/api/portrait").get_json()
    rep.check(st8["dimension_mismatch"] is True, "尺寸不一致被检出于状态")
    r = client.post("/api/portrait/solve")
    body = r.get_json()
    rep.check(r.status_code == 409 and any(c["code"] == "frame_size_mismatch"
                                          for c in body["conflicts"]),
              "尺寸不一致时排布给出 frame_size_mismatch 冲突")



# ---------------------------------------------------------------------------
# 场景 H：排布最少换构图（与穷举对照）、补拍确认替换后的主体框确认
# ---------------------------------------------------------------------------

def _brute_min_cuts(boxes: list, allowed: list[bool], cw: int, ch: int,
                    width: int, height: int) -> int | None:
    """穷举所有合法分段，返回最少换构图次数；无法分段返回 None。"""
    n = len(boxes)

    def feasible(i: int, j: int) -> bool:
        lo_x, hi_x = 0, width - cw
        lo_y, hi_y = 0, height - ch
        for k in range(i, j + 1):
            b = boxes[k]
            if not b:
                continue
            lo_x = max(lo_x, b["x"] + b["w"] - cw)
            hi_x = min(hi_x, b["x"])
            lo_y = max(lo_y, b["y"] + b["h"] - ch)
            hi_y = min(hi_y, b["y"])
        return lo_x <= hi_x and lo_y <= hi_y

    import functools

    @functools.lru_cache(maxsize=None)
    def dp(i: int):
        if i == n:
            return 0
        best = None
        for j in range(i, n):
            if not feasible(i, j):
                break
            if j != n - 1 and not allowed[j]:
                continue
            rest = dp(j + 1)
            if rest is None:
                continue
            cand = rest + (0 if j == n - 1 else 1)
            best = cand if best is None else min(best, cand)
        return best

    return dp(0)


def scenario_portrait_optimality(rep: Report) -> None:
    rep.section("场景 H：排布换构图次数与穷举一致；补拍确认替换后需重新确认主体框")
    import random

    rng = random.Random(20261203)
    W, H = 120, 160
    mismatches = 0
    for case in range(10):
        app, client, _ = fresh_app(rep, f"pickup-h{case}-")
        n = rng.randint(3, 7)
        pngs, boxes = [], []
        for i in range(n):
            bx = rng.randint(0, W - 20)
            by = rng.randint(0, H - 20)
            bw = rng.randint(5, 20)
            bh = rng.randint(5, 20)
            bx = min(bx, W - bw)
            by = min(by, H - bh)
            boxes.append({"x": bx, "y": by, "w": bw, "h": bh})
            pngs.append((f"r{i}.png", _png_with_marks(W, H, [(bx + 1, by + 1)],
                                                      (rng.randint(0, 60), 30, 40))))
        upload_pngs(client, pngs)
        ids = get_ids(client)
        allowed = [rng.random() < 0.45 for _ in range(n)]
        allowed[-1] = False
        cw = rng.choice([30, 40, 50])
        ch = rng.choice([40, 50, 60])
        _portrait_setup(client, cw, ch, [
            {"id": ids[i], "box": boxes[i], "cut_after": allowed[i]}
            for i in range(n)
        ])
        r = client.post("/api/portrait/solve")
        body = r.get_json()
        expected = _brute_min_cuts(boxes, allowed, cw, ch, W, H)
        if expected is None:
            if r.status_code != 409 or body["ok"]:
                mismatches += 1
        else:
            if r.status_code != 200 or body["cut_count"] != expected:
                mismatches += 1
            # 段结构必须真正覆盖 1..n 且段内裁窗可行
            segs = body["segments"]
            if segs:
                covered = []
                for s in segs:
                    covered.extend(range(s["start"], s["end"] + 1))
                if covered != list(range(n)):
                    mismatches += 1
    rep.check(mismatches == 0,
              "10 组随机镜头：排布结果与穷举的最少换构图次数一致",
              f"mismatches={mismatches}")

    # ---- 补拍确认替换也会把带框画格标记为待重新确认 ----
    app, client, _ = fresh_app(rep, "pickup-h-confirm-")
    p1 = _png_with_marks(W, H, [(10, 10)], (20, 20, 30))
    p2 = _png_with_marks(W, H, [(60, 80)], (40, 20, 30))
    upload_pngs(client, [("a.png", p1), ("b.png", p2)])
    ids = get_ids(client)
    _portrait_setup(client, 60, 80, [
        {"id": ids[0], "box": {"x": 5, "y": 5, "w": 10, "h": 10}},
        {"id": ids[1], "box": {"x": 55, "y": 75, "w": 10, "h": 10}, "cut_after": True},
    ])
    r = client.post("/api/portrait/solve")
    rep.check(r.status_code == 200 and r.get_json()["ok"], "两段排布成功")
    oid = client.post("/api/orders", json={"name": "确认换图单", "frame_ids": [ids[0]]}).get_json()["order"]["id"]
    iid = client.get(f"/api/orders/{oid}").get_json()["evaluation"]["items"][0]["id"]
    upload_one(client, f"/api/orders/{oid}/items/{iid}/upload", "a-r.png",
               _png_with_marks(W, H, [(8, 8)], (10, 90, 10)))
    r = client.post(f"/api/orders/{oid}/confirm")
    rep.check(r.status_code == 200 and r.get_json()["ok"], "补拍单确认替换成功")
    st = client.get("/api/portrait").get_json()
    rep.check(st["has_stale_boxes"] is True,
              "补拍确认替换后，带框画格同样需要重新确认主体框")
    r = client.post("/api/portrait/solve")
    rep.check(r.status_code == 409
              and any(c["code"] == "subject_stale" for c in r.get_json()["conflicts"]),
              "补拍替换后未重新确认主体框 → 排布被拦下")


def main() -> int:
    rep = Report()
    scenario_happy(rep)
    scenario_conflict(rep)
    scenario_target_deleted(rep)
    scenario_boundary_reorder(rep)
    scenario_persistence(rep)
    scenario_html_flow(rep)
    scenario_portrait(rep)
    scenario_portrait_optimality(rep)

    print(f"\n{'#' * 72}\n自测汇总：通过 {rep.passed} 项，失败 {rep.failed} 项")
    if rep.failures:
        print("\n失败明细：")
        for name, detail in rep.failures:
            print(f"  - {name} :: {detail}")
        return 1
    print("全部自测通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
