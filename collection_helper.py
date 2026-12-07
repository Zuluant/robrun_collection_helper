# -*- coding: utf-8 -*-
"""
Помощник для Стола коллекций (безопасная версия).

Программа НЕ рисует ничего поверх игры, НЕ перехватывает клавиатуру и никак не
взаимодействует с процессом игры. Она работает только с обычными скриншотами:

  1. В игре нажми PrtSc (стандартный скриншот Windows — картинка попадает в буфер обмена).
  2. Программа сама заметит новую картинку в буфере и покажет её в своём окне,
     отметив зелёным предметы, которые подходят для Стола коллекций.

Также можно открыть сохранённый скриншот кнопкой «Открыть скриншот».
Иконки предметов берутся с сайта с иконками (скачиваются сами при первом запуске).
"""
import json
import os
import sys
import threading
import queue
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import tkinter as tk
from tkinter import filedialog

try:
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont, ImageGrab, ImageTk
except ImportError as e:  # pragma: no cover
    print("Не хватает библиотеки:", e)
    print("Запусти start.bat — он установит всё нужное.")
    input("Enter для выхода...")
    sys.exit(1)

BASE = Path(__file__).resolve().parent
ICONS = BASE / "icons"
NOT_COLLECTIBLE = "__not_collectible__"
NOT_COLLECTIBLE_LABEL = "НЕ для коллекций"
COARSE_PX = 34
WORKERS = max(2, min(16, (os.cpu_count() or 4)))


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def get_font(size):
    for name in ("segoeuib.ttf", "arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def set_dpi_aware():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


# ================================================================ data
class Catalog:
    def __init__(self, path):
        data = load_json(path, {"tiers": []})
        self.icon_url = data.get("icon_url", "")
        self.items = {}       # id -> {"en","ru","sets":[...]}
        self.disabled = set()
        self.min_score = {}   # свой порог для отдельных предметов (поле "min_score" в items.json)
        for tier in data.get("tiers", []):
            on = tier.get("enabled", True)
            for i, s in enumerate(tier.get("sets", []), 1):
                for it in s:
                    iid = it["id"]
                    if "min_score" in it:
                        self.min_score[iid] = float(it["min_score"])
                    if not on:
                        self.disabled.add(iid)
                        continue
                    cnt = int(it.get("count", 1))
                    label = f"{tier['name']} {i}" + (f" ×{cnt}" if cnt > 1 else "")
                    rec = self.items.setdefault(iid, {"en": it.get("en", iid), "ru": it.get("ru", ""), "sets": []})
                    rec["sets"].append(label)
        self.disabled -= set(self.items)

    def name(self, iid):
        if iid == NOT_COLLECTIBLE:
            return NOT_COLLECTIBLE_LABEL
        r = self.items.get(iid)
        if not r:
            return iid
        return f"{r['ru']} / {r['en']}" if r["ru"] and r["ru"] != r["en"] else r["en"]


class Tpl:
    """Шаблон в масштабе экрана: bgr + маска (или None)."""
    __slots__ = ("iid", "bgr", "mask", "kind", "mask2")

    def __init__(self, iid, bgr, mask, kind, mask2=None):
        self.iid, self.bgr, self.mask, self.kind = iid, bgr, mask, kind
        self.mask2 = mask2   # маска без правого нижнего угла (там цифры количества)


class Icon:
    """Иконка с сайта в исходном размере."""

    def __init__(self, iid, path):
        im = Image.open(path).convert("RGBA")
        a = np.array(im)
        self.iid = iid
        self.canvas = max(a.shape[:2])
        alpha = a[:, :, 3]
        bgr = cv2.cvtColor(a[:, :, :3], cv2.COLOR_RGB2BGR)
        ys, xs = np.where(alpha > 40)
        if len(xs) == 0:
            raise ValueError("пустая иконка")
        if (alpha < 250).mean() < 0.02:     # непрозрачная картинка — без маски
            self.bgr, self.mask = bgr, None
        else:
            y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
            self.bgr = bgr[y0:y1, x0:x1].copy()
            self.mask = ((alpha[y0:y1, x0:x1] > 127) * 255).astype(np.uint8)

    def scaled(self, s):
        h, w = self.bgr.shape[:2]
        nw, nh = max(4, round(w * s)), max(4, round(h * s))
        bgr = cv2.resize(self.bgr, (nw, nh), interpolation=cv2.INTER_AREA)
        mask = None
        if self.mask is not None:
            mask = cv2.resize(self.mask, (nw, nh), interpolation=cv2.INTER_AREA)
            mask = ((mask > 127) * 255).astype(np.uint8)
        return Tpl(self.iid, bgr, mask, "icon", corner_cut(mask, nh, nw))


# ================================================================ matching
def corner_cut(mask, h, w):
    """Маска без нижних углов: там игра рисует количество («2», «0/10») и значок лупы."""
    m = mask if mask is not None else np.full((h, w), 255, np.uint8)
    cut = m.copy()
    cut[int(h * 0.68):, int(w * 0.40):] = 0     # справа внизу — количество
    cut[int(h * 0.68):, :int(w * 0.30)] = 0     # слева внизу — значок лупы
    if cut.mean() < 0.35 * m.mean():
        return None
    return cut


def resize_tpl(t, k):
    """-> (bgr, mask, mask2) в масштабе k."""
    if abs(k - 1) < 1e-6:
        return t.bgr, t.mask, t.mask2
    h, w = t.bgr.shape[:2]
    nw, nh = max(4, round(w * k)), max(4, round(h * k))
    interp = cv2.INTER_AREA if k < 1 else cv2.INTER_LINEAR

    def rm(m):
        if m is None:
            return None
        r = ((cv2.resize(m, (nw, nh), interpolation=interp) > 127) * 255).astype(np.uint8)
        return None if r.min() == 255 else r

    return cv2.resize(t.bgr, (nw, nh), interpolation=interp), rm(t.mask), rm(t.mask2)


def match(img, tpl_bgr, tpl_mask):
    h, w = tpl_bgr.shape[:2]
    if h > img.shape[0] or w > img.shape[1]:
        return None
    if tpl_mask is not None:
        res = cv2.matchTemplate(img, tpl_bgr, cv2.TM_CCOEFF_NORMED, mask=tpl_mask)
        res[~np.isfinite(res)] = 0
        res[res > 1.001] = 0
    else:
        res = cv2.matchTemplate(img, tpl_bgr, cv2.TM_CCOEFF_NORMED)
    return res


def shrink(t, c):
    if c >= 0.999:
        return t.bgr, t.mask
    h, w = t.bgr.shape[:2]
    nw, nh = max(4, round(w * c)), max(4, round(h * c))
    bgr = cv2.resize(t.bgr, (nw, nh), interpolation=cv2.INTER_AREA)
    mask = None
    if t.mask is not None:
        mask = ((cv2.resize(t.mask, (nw, nh), interpolation=cv2.INTER_AREA) > 127) * 255).astype(np.uint8)
        if mask.min() == 255:
            mask = None
    return bgr, mask


def peaks(res, thr, limit=30, top=4):
    """Локальные максимумы >= thr, плюс несколько лучших в любом случае (их проверит точный проход)."""
    if res is None:
        return []
    k = np.ones((3, 3), np.uint8)
    local = res >= cv2.dilate(res, k)
    ys, xs = np.nonzero(local & (res >= thr))
    if len(xs) > limit:
        idx = np.argsort(res[ys, xs])[-limit:]
        ys, xs = ys[idx], xs[idx]
    pts = set(zip(xs.tolist(), ys.tolist()))
    ys2, xs2 = np.nonzero(local & (res > 0.3))
    if len(xs2):
        idx = np.argsort(res[ys2, xs2])[-top:]
        pts.update(zip(xs2[idx].tolist(), ys2[idx].tolist()))
    return list(pts)


def nms(found):
    found.sort(key=lambda t: t[5], reverse=True)
    kept = []
    for f in found:
        x, y, w, h = f[:4]
        ok = True
        for k in kept:
            kx, ky, kw, kh = k[:4]
            ix = max(0, min(x + w, kx + kw) - max(x, kx))
            iy = max(0, min(y + h, ky + kh) - max(y, ky))
            if ix * iy and ix * iy / min(w * h, kw * kh) > 0.3:
                ok = False
                break
        if ok:
            kept.append(f)
    return kept


def find_all(img, tpls, thr, coarse_drop=0.3, pool=None, jitter=(0.94, 1.0, 1.06), item_thr=None):
    """Грубый поиск на уменьшенной картинке + точная проверка кандидатов
    (с небольшим подбором масштаба). -> [(x,y,w,h,iid,score)]"""
    if not tpls:
        return []
    sizes = sorted(max(t.bgr.shape[:2]) for t in tpls)
    c = min(1.0, COARSE_PX / max(1, sizes[len(sizes) // 2]))
    small = cv2.resize(img, None, fx=c, fy=c, interpolation=cv2.INTER_AREA) if c < 0.999 else img
    # лёгкое размытие сглаживает разницу в отрисовке тонких деталей (цепочки, кольца)
    sigma = max(1.0, sizes[len(sizes) // 2] / 35.0)
    img_b = cv2.GaussianBlur(img, (0, 0), sigma)

    def area(t):
        return float((t.mask > 0).sum()) if t.mask is not None else float(t.bgr.shape[0] * t.bgr.shape[1])

    areas = sorted(area(t) for t in tpls)
    med_area = max(1.0, areas[len(areas) // 2])

    def one(t):
        out = []
        sb, sm, sm2 = resize_tpl(t, c)
        cand = peaks(match(small, sb, sm2 if sm2 is not None else sm), thr - coarse_drop)
        if not cand:
            return out
        vs = [resize_tpl(t, j) for j in jitter]
        vs = [(b, cv2.GaussianBlur(b, (0, 0), sigma), m, m2) for b, m, m2 in vs]
        H, W = t.bgr.shape[:2]
        pad = int(2 / c) + int(max(H, W) * 0.08) + 4
        for cx, cy in cand:
            x0 = max(0, int(cx / c) - pad)
            y0 = max(0, int(cy / c) - pad)
            sl = (slice(y0, y0 + H + 2 * pad), slice(x0, x0 + W + 2 * pad))
            roi, roi_b = img[sl], img_b[sl]
            sharp = blur = None
            for vb, vbb, vm, vm2 in vs:
                for m in (vm, vm2) if vm2 is not None else (vm,):
                    r = match(roi, vb, m)
                    if r is not None:
                        sharp = max(sharp or 0.0, float(r.max()))
                    r = match(roi_b, vbb, m)
                    if r is not None:
                        _, mx, _, ml = cv2.minMaxLoc(r)
                        if blur is None or mx > blur[0]:
                            blur = (mx, ml, vb.shape[1], vb.shape[0])
            if sharp is None or blur is None:
                continue
            # итог = среднее резкого и размытого совпадения: размытие спасает тонкие детали,
            # резкое отсекает просто похожие по форме предметы
            score = (sharp + blur[0]) / 2
            # у маленьких/тонких иконок (тюбики, зажигалки) мало деталей — для них порог строже
            need = max(thr, (item_thr or {}).get(t.iid, 0.0)) + (0.04 if area(t) < 0.4 * med_area else 0.0)
            if score >= need:
                _, ml, w, h = blur
                out.append((x0 + ml[0], y0 + ml[1], w, h, t.iid, float(score)))
        return out

    found = []
    if pool:
        for r in pool.map(one, tpls):
            found += r
    else:
        for t in tpls:
            found += one(t)
    return nms(found)


def calibrate(img, icons, pool, progress=None):
    """Подбирает масштаб иконок: размер иконки на экране = canvas * s. -> (s, score) или (None, score)."""
    canv = float(np.median([ic.canvas for ic in icons]))
    c0 = min(1.0, 640.0 / img.shape[1])          # грубый проход всегда на картинке ~640 px шириной
    small = cv2.resize(img, None, fx=c0, fy=c0, interpolation=cv2.INTER_AREA) if c0 < 0.999 else img
    sizes = []
    px = 40.0   # меньше 40 px иконки в игре не бывают, а мелкие шаблоны «находятся» где угодно
    while px <= 260:
        sizes.append(px)
        px *= 1.12
    best = (0.0, None)
    for n, px in enumerate(sizes):
        s = px / canv

        def one(ic):
            t = ic.scaled(s * c0)
            if min(t.bgr.shape[:2]) < 6:
                return 0.0
            r = match(small, t.bgr, t.mask)
            return 0.0 if r is None else float(r.max())

        vals = sorted(pool.map(one, icons), reverse=True)
        score = float(np.mean(vals[:2]))
        if score > best[0]:
            best = (score, s)
        if progress:
            progress(n + 1, len(sizes))
    if best[1] is None or best[0] < 0.8:
        return None, best[0]
    # уточнение на полном разрешении вокруг лучшего масштаба
    s0 = best[1]
    top_ids = None
    best_fine = best
    for k in np.linspace(0.9, 1.1, 11):
        s = s0 * k
        tpls = [ic.scaled(s) for ic in icons]
        if top_ids is None:
            res = find_all(img, tpls, 0.55, coarse_drop=0.1, pool=pool)
            top_ids = {r[4] for r in res[:5]} or {ic.iid for ic in icons}
        sel = [t for t in tpls if t.iid in top_ids]
        res = find_all(img, sel, 0.5, coarse_drop=0.1, pool=pool)
        sc = float(np.mean([r[5] for r in res[:3]])) if res else 0
        if sc > best_fine[0]:
            best_fine = (sc, s)
    # проверка: при найденном масштабе на скрине должен уверенно находиться хотя бы один предмет
    s_fin = best_fine[1]
    check = find_all(img, [ic.scaled(s_fin) for ic in icons], 0.85, pool=pool)
    if not check:
        return None, best_fine[0]
    return s_fin, best_fine[0]


# ================================================================ app
BG = "#161616"
PANEL = "#202020"
FG = "#e8e8e8"
MUTED = "#9a9a9a"
ACCENT = "#2e7d32"


class App:
    def __init__(self):
        set_dpi_aware()
        self.cfg_path = BASE / "config.json"
        self.cfg = load_json(self.cfg_path, {})
        self.catalog = Catalog(BASE / "items.json")
        self.pool = ThreadPoolExecutor(WORKERS)
        self.q = queue.Queue()
        self.icons = []
        self.icons_ready = False
        self.busy = False
        self.pending = None          # картинка, ждущая окончания загрузки иконок/текущего скана
        self.last_clip = None
        self.last_seq = None
        self.last_sig = None
        self.start_time = time.time()
        self.result = None           # PIL-картинка с отметками
        self.photo = None

        r = self.root = tk.Tk()
        r.title("Стол коллекций — помощник")
        r.configure(bg=BG)
        r.geometry("1200x780")
        r.minsize(700, 450)

        top = tk.Frame(r, bg=PANEL, padx=10, pady=8)
        top.pack(fill="x")
        btn = dict(bg="#333", fg=FG, activebackground="#444", activeforeground=FG, relief="flat",
                   padx=12, pady=5, font=("Segoe UI", 10), cursor="hand2")
        tk.Button(top, text="Открыть скриншот…", command=self.open_file, **btn).pack(side="left")
        tk.Button(top, text="Вставить из буфера", command=self.paste, **btn).pack(side="left", padx=6)
        self.watch = tk.BooleanVar(value=self.cfg.get("watch_clipboard", True))
        tk.Checkbutton(top, text="Ловить PrtSc автоматически", variable=self.watch, bg=PANEL, fg=FG,
                       selectcolor="#333", activebackground=PANEL, activeforeground=FG,
                       font=("Segoe UI", 10), command=self.save_opts).pack(side="left", padx=10)
        self.ontop = tk.BooleanVar(value=self.cfg.get("always_on_top", False))
        tk.Checkbutton(top, text="Окно поверх остальных", variable=self.ontop, bg=PANEL, fg=FG,
                       selectcolor="#333", activebackground=PANEL, activeforeground=FG,
                       font=("Segoe UI", 10), command=self.save_opts).pack(side="left")
        tk.Button(top, text="Подобрать размер заново", command=self.reset_calibration, **btn).pack(side="right")

        self.status = tk.Label(r, text="Загружаю иконки…", bg=BG, fg=MUTED, anchor="w",
                               font=("Segoe UI", 10), padx=10, pady=4)
        self.status.pack(fill="x")

        body = tk.Frame(r, bg=BG)
        body.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(body, bg="#0c0c0c", highlightthickness=0)
        self.canvas.pack(side="left", fill="both", expand=True)
        side = tk.Frame(body, bg=PANEL, width=300)
        side.pack(side="right", fill="y")
        side.pack_propagate(False)
        tk.Label(side, text="Подходит для коллекций", bg=PANEL, fg=FG, font=("Segoe UI", 11, "bold"),
                 anchor="w", padx=10, pady=8).pack(fill="x")
        self.listbox = tk.Listbox(side, bg=PANEL, fg=FG, font=("Segoe UI", 10), relief="flat",
                                  highlightthickness=0, selectbackground=ACCENT, activestyle="none")
        self.listbox.pack(fill="both", expand=True, padx=6, pady=(0, 8))

        self.canvas.bind("<Configure>", lambda e: self.render())
        self.root.bind("<Control-v>", lambda e: self.paste())
        self.save_opts(save=False)
        self.show_hint()

        threading.Thread(target=self.prepare_icons, daemon=True).start()
        self.root.after(100, self.poll)
        # калибровка привязана к разрешению экрана, а не к размеру картинки
        # (вырезанный кусок экрана имеет тот же масштаб иконок)
        self.screen_key = f"{self.root.winfo_screenwidth()}x{self.root.winfo_screenheight()}"
        self.root.after(700, self.check_clipboard)

    # ------------------------------------------------ ui helpers
    def set_status(self, text, color=MUTED):
        self.status.configure(text=text, fg=color)

    def save_opts(self, save=True):
        self.root.attributes("-topmost", bool(self.ontop.get()))
        self.cfg["watch_clipboard"] = bool(self.watch.get())
        self.cfg["always_on_top"] = bool(self.ontop.get())
        if save:
            self.save_cfg()

    def save_cfg(self):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, ensure_ascii=False, indent=2)

    def show_hint(self):
        self.canvas.delete("all")
        w = max(self.canvas.winfo_width(), 600)
        h = max(self.canvas.winfo_height(), 400)
        self.canvas.create_text(
            w // 2, h // 2, fill=MUTED, font=("Segoe UI", 13), justify="center",
            text="Открой инвентарь в игре и нажми PrtSc.\n\n"
                 "Скриншот появится здесь, а предметы для Стола коллекций\nбудут отмечены зелёным.\n\n"
                 "Можно также открыть сохранённый скриншот или нажать Ctrl+V.")

    # ------------------------------------------------ icons
    def prepare_icons(self):
        ICONS.mkdir(exist_ok=True)
        ids = list(self.catalog.items)
        missing = [i for i in ids if not (ICONS / f"{i}.webp").exists()]
        if missing and self.catalog.icon_url:
            self.q.put(("status", (f"Скачиваю иконки предметов с сайта с иконками: {len(missing)} шт…", MUTED)))

            def dl(iid):
                try:
                    req = urllib.request.Request(self.catalog.icon_url.format(id=iid),
                                                 headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        (ICONS / f"{iid}.webp").write_bytes(resp.read())
                except Exception as e:
                    print("Не скачалась иконка", iid, e)

            list(self.pool.map(dl, missing))
        icons = []
        for iid in ids:
            p = ICONS / f"{iid}.webp"
            if p.exists():
                try:
                    icons.append(Icon(iid, p))
                except Exception as e:
                    print("Плохая иконка", iid, e)
        self.icons = icons
        self.icons_ready = True
        if icons:
            msg = f"Готово: {len(icons)} иконок. Открой инвентарь в игре и нажми PrtSc."
            if len(icons) < len(ids):
                msg += f"  (не загрузилось {len(ids) - len(icons)} — проверь интернет и перезапусти)"
            self.q.put(("status", (msg, FG)))
        else:
            self.q.put(("status", ("Не удалось скачать иконки с сайта с иконками. Проверь интернет и перезапусти.", "#ff7070")))
        self.q.put(("ready", None))

    # ------------------------------------------------ input
    @staticmethod
    def clip_seq():
        try:
            import ctypes
            return int(ctypes.windll.user32.GetClipboardSequenceNumber())
        except Exception:
            return None

    @staticmethod
    def grab_clip():
        for _ in range(4):                    # буфер бывает занят другой программой — пробуем ещё
            try:
                return ImageGrab.grabclipboard()
            except Exception:
                time.sleep(0.15)
        return None

    def check_clipboard(self):
        try:
            if self.watch.get():
                seq = self.clip_seq()
                if seq is not None:
                    if self.last_seq is None:
                        self.last_seq = seq           # то, что было в буфере до запуска, не трогаем
                    elif seq != self.last_seq:
                        self.last_seq = seq
                        self.root.after(250, self.read_clip_after_change)
                else:                                 # не Windows — сравниваем саму картинку
                    im = self.grab_clip()
                    if isinstance(im, Image.Image):
                        sig = self.signature(im)
                        if self.last_clip is None:
                            self.last_clip = sig
                        elif sig != self.last_clip:
                            self.last_clip = sig
                            self.process(im, "буфер обмена")
                    elif self.last_clip is None:
                        self.last_clip = ("empty",)
        finally:
            self.root.after(500, self.check_clipboard)

    def read_clip_after_change(self):
        im = self.grab_clip()
        if isinstance(im, Image.Image):
            self.process(im, "буфер обмена")
        elif isinstance(im, list) and im and str(im[0]).lower().endswith((".png", ".jpg", ".jpeg", ".bmp")):
            self.open_path(im[0])

    def paste(self):
        try:
            im = ImageGrab.grabclipboard()
        except Exception:
            im = None
        if isinstance(im, Image.Image):
            self.process(im)
        elif isinstance(im, list) and im:
            self.open_path(im[0])
        else:
            self.set_status("В буфере обмена нет картинки.", "#ff7070")

    def open_file(self):
        p = filedialog.askopenfilename(title="Скриншот инвентаря",
                                       filetypes=[("Картинки", "*.png *.jpg *.jpeg *.bmp *.webp"), ("Все", "*.*")])
        if p:
            self.open_path(p)

    def open_path(self, p):
        try:
            with Image.open(p) as im:
                im.load()
                self.process(im.copy(), Path(p).name)
        except Exception as e:
            self.set_status(f"Не смог открыть файл: {e}", "#ff7070")

    # ------------------------------------------------ processing
    @staticmethod
    def signature(pil):
        return (pil.size, pil.convert("L").resize((16, 16)).tobytes())

    def process(self, pil, source=""):
        sig = self.signature(pil)
        self.last_sig = sig
        img = cv2.cvtColor(np.array(pil.convert("RGB")), cv2.COLOR_RGB2BGR)
        if not self.icons_ready or self.busy:
            self.pending = img
            self.set_status("Скриншот получен, жду…")
            return
        if source:
            self.set_status(f"Получен скриншот ({source}, {img.shape[1]}×{img.shape[0]}), ищу предметы…")
        if not self.icons:
            self.set_status("Нет иконок: проверь интернет и перезапусти программу.", "#ff7070")
            return
        self.busy = True
        key = self.screen_key
        s = self.cfg.get("calibration", {}).get(key)
        thr = float(self.cfg.get("min_score", 0.85))

        def work():
            nonlocal s
            t0 = time.time()
            try:
                if not s:
                    self.q.put(("status", ("Первый раз для этого разрешения: подбираю размер иконок "
                                           "(10–40 сек, один раз)…", "#ffd166")))

                    def prog(n, total):
                        self.q.put(("status", (f"Подбираю размер иконок… {int(n / total * 100)}%", "#ffd166")))

                    s, score = calibrate(img, self.icons, self.pool, prog)
                    if s is None:
                        self.q.put(("done", (img, [], 0, "Не нашёл на скриншоте предметов из коллекций. "
                                                         "Сделай скриншот инвентаря, где точно есть такой предмет.")))
                        return
                    self.q.put(("calibrated", (key, s)))
                self.q.put(("status", ("Ищу предметы…", MUTED)))
                tpls = [ic.scaled(float(s)) for ic in self.icons]
                res = find_all(img, tpls, thr, pool=self.pool, item_thr=self.catalog.min_score)
                self.q.put(("done", (img, res, time.time() - t0, None)))
            except Exception as e:
                self.q.put(("done", (img, [], 0, f"Ошибка: {e}")))

        threading.Thread(target=work, daemon=True).start()

    def reset_calibration(self):
        self.cfg["calibration"] = {}
        self.save_cfg()
        self.set_status("Размер иконок сброшен — подберётся заново на следующем скриншоте.", FG)

    def poll(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "status":
                    self.set_status(*val)
                elif kind == "calibrated":
                    k, s = val
                    self.cfg.setdefault("calibration", {})[k] = round(float(s), 5)
                    self.save_cfg()
                elif kind == "done":
                    self.on_done(*val)
                elif kind == "ready" and self.pending is not None:
                    img, self.pending = self.pending, None
                    self.process(Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB)))
        except queue.Empty:
            pass
        self.root.after(80, self.poll)

    def on_done(self, img, matches, dt, err):
        self.busy = False
        a = float(self.cfg.get("mark_alpha", 0.45))
        over = img.copy()
        for x, y, w, h, iid, sc in matches:
            cv2.rectangle(over, (x, y), (x + w, y + h), (68, 255, 34), -1)
        out = cv2.addWeighted(over, a, img, 1 - a, 0)
        pil = Image.fromarray(cv2.cvtColor(out, cv2.COLOR_BGR2RGB))
        dr = ImageDraw.Draw(pil)
        font = get_font(max(12, img.shape[0] // 80))
        counts = {}
        for x, y, w, h, iid, sc in matches:
            dr.rectangle([x, y, x + w, y + h], outline=(34, 255, 68), width=3)
            sets = self.catalog.items[iid]["sets"]
            if self.cfg.get("show_labels", True):
                dr.text((x + 3, y + 2), "\n".join(sets[:2]), fill=(255, 255, 255), font=font,
                        stroke_width=2, stroke_fill=(0, 0, 0))
            counts[iid] = counts.get(iid, 0) + 1
        self.result = pil
        self.render()

        self.listbox.delete(0, "end")
        for iid in sorted(counts, key=lambda i: self.catalog.name(i).lower()):
            it = self.catalog.items[iid]
            n = counts[iid]
            self.listbox.insert("end", (f"{n}× " if n > 1 else "") + (it["ru"] or it["en"]))
            self.listbox.insert("end", "     " + ", ".join(it["sets"]))
            self.listbox.itemconfig("end", fg=MUTED)
        if err:
            self.set_status(err, "#ff7070")
        else:
            self.set_status(f"Подходит для коллекций: {len(matches)} шт.  ({dt:.1f} c)   "
                            f"Нажми PrtSc в игре для нового скана.", FG)
        if self.pending is not None:
            img2, self.pending = self.pending, None
            self.process(Image.fromarray(cv2.cvtColor(img2, cv2.COLOR_BGR2RGB)))

    def render(self):
        if self.result is None:
            return self.show_hint()
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        if cw < 10 or ch < 10:
            return
        k = min(cw / self.result.width, ch / self.result.height)
        im = self.result.resize((max(1, int(self.result.width * k)), max(1, int(self.result.height * k))),
                                Image.LANCZOS)
        self.photo = ImageTk.PhotoImage(im)
        self.canvas.delete("all")
        self.canvas.create_image(cw // 2, ch // 2, image=self.photo)

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
