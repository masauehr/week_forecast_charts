#!/usr/bin/env python
# coding: utf-8
"""アンサンブル平均場（ECMWF ENS・GEFS）から気象庁ビューア風の天気図PNGを描画する。

nwp_chart_web の nwp_charts.py をコピーして週間予報（アンサンブル平均）用に調整したもの（共通部品化しない方針）。
入力 F は nwp_chart_web の load_fields と同じ辞書（fetch_gefs.load_F / fetch_ens 側の変換が作る）。
図種: surf / tenki / z500 / jet300 / jet200 / t300 / t500 / t700 / t850 / ept850 / t925
  ・850hPaは重ねず2種（t850=気温・湿数・風、ept850=相当温位・風）。SSIは平均場では対流不安定が平滑化されて意味が薄いので使わない。
  ・湿数・相当温位は「アンサンブル平均場（気温・湿度）から計算」（メンバーごとに計算して平均したものではない）。
  ・図種ごとに必要な気圧面（CHARTS の levels）が F に無ければ作らない（charts_for）。
地域: japan（日本周辺・ランベルト） / okinawa（沖縄周辺・正距円筒） / asia（東アジア広域）
"""
import os
import sys

_proj = os.path.join(sys.prefix, "share", "proj")
if os.path.isdir(_proj):
    os.environ.setdefault("PROJ_LIB", _proj)

# 並列実行時のスレッド競合（sys時間の暴走）を避ける。numpy を import する前に設定
for _k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_k, "1")

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import cartopy.crs as ccrs
import cartopy.feature as cfeature
from datetime import timedelta
from matplotlib.collections import LineCollection
from scipy.ndimage import gaussian_filter, zoom, maximum_filter, minimum_filter

PC = ccrs.PlateCarree()
KT = 1.94384  # m/s → kt

# 画像サイズ（サンプルと同じ 950×760。下部 42px はキャプション帯）
FIG_W, FIG_H, DPI = 9.5, 7.6, 100
MAP_RECT = [0.002, 42 / 760, 0.996, 716 / 760]
MAP_ASPECT = (0.996 * 9.5) / (716 / 100)  # 地図部分の縦横比（幅/高さ）

# ---------------------------------------------------------------- 地域定義
# 等値線ラベルの「重点域」（lon0,lon1,lat0,lat1）。地域の label_zones に名前で指定すると、
# その箱の中を通る等値線には、自動配置でラベルが付かなかった場合でも必ず1つラベルを付ける（nwp_chart_web と同じ）。
LABEL_ZONES = {
    "east_china_sea": (121.0, 131.0, 25.0, 33.0),   # 東シナ海
    # 日本全国（地域の設定ファイルで「沖縄周辺」を他の地域に入れ替えるときに使う。nwp_chart_web と同じ定義）
    "hokkaido": (139.5, 146.0, 41.5, 45.5),         # 北海道
    "tohoku": (139.0, 143.0, 37.0, 41.5),           # 東北
    "kanto": (138.5, 141.5, 34.5, 37.5),            # 関東
    "chubu": (136.0, 139.0, 34.5, 37.5),            # 中部
    "kinki": (134.0, 137.0, 33.5, 36.0),            # 近畿
    "chugoku_shikoku": (131.0, 134.5, 32.5, 35.5),  # 中国・四国
    "kyushu": (129.5, 132.0, 31.0, 34.0),           # 九州
    "japan_sea": (130.0, 139.0, 36.0, 42.0),        # 日本海
    "pacific_south": (133.0, 143.0, 29.0, 34.5),    # 本州南岸の太平洋
    "pacific_east": (141.0, 148.0, 35.0, 42.0),     # 東日本の太平洋
}

# center: 投影中心(lon,lat)  width_km: 地図幅  bbox: データ切り出し範囲(lon0,lon1,lat0,lat1)
REGIONS = {
    "japan": dict(label="日本周辺", kind="lcc", center=(133.0, 36.0), width_km=4400,
                  bbox=(95, 180, 5, 68), barb_n=20, coast="10m", zoom=2,
                  label_zones=("east_china_sea",)),
    "okinawa": dict(label="沖縄周辺", kind="pc", center=(128.0, 27.0), width_deg=24.0,
                    bbox=(105, 152, 8, 46), barb_n=16, coast="10m", zoom=3,
                    label_zones=("east_china_sea",)),
    "asia": dict(label="東アジア広域", kind="lcc", center=(115.0, 33.0), width_km=8600,
                 bbox=(55, 180, -8, 80), barb_n=24, coast="50m", zoom=1),
}


# ---------------------------------------------------------------- 地域の設定ファイル（任意）
# 「沖縄周辺」など既存の地域の範囲・名前を、設定ファイルで別の地域（九州・関東など）に入れ替えられる（nwp_chart_web と同じ仕組み。共通部品化せずコピー）。
# 置き場所: 環境変数 WFC_REGION_CONFIG、無ければこのフォルダの region_config.json（git除外・無ければ何もしない）。
# 地域を増やすことはしない（公開サイトの容量のため）。キー（okinawa 等）は画像の置き場なので変えず、中身だけ入れ替える。
# 書式は region_config.example.json と README を参照。
REGION_CONFIG_KEYS = {"label", "kind", "center", "width_deg", "width_km", "bbox", "barb_n", "coast", "zoom", "label_zones"}
DATA_RANGE = (0.0, 360.0, -90.0, 90.0)   # 取得データは全球（経度は 0..360）。bbox はこの中


def _num4(v, name):
    if not (isinstance(v, (list, tuple)) and len(v) == 4 and all(isinstance(x, (int, float)) for x in v)):
        raise ValueError(f"{name} は数値4つの並びで指定してください")
    return tuple(float(x) for x in v)


def apply_region_config(cfg, regions=None, zones=None):
    """設定（dict）を地域定義へ反映する。不正なら ValueError（何も変更しない）。"""
    regions = REGIONS if regions is None else regions
    zones = LABEL_ZONES if zones is None else zones
    new_zones = {}
    for name, box_ in (cfg.get("label_zones") or {}).items():
        lon0, lon1, lat0, lat1 = _num4(box_, f"label_zones.{name}")
        if not (lon0 < lon1 and lat0 < lat1):
            raise ValueError(f"label_zones.{name} は (東経の小,大, 北緯の小,大) の順で指定してください")
        new_zones[name] = (lon0, lon1, lat0, lat1)
    known = {**zones, **new_zones}
    new_regions = {}
    for key, over in (cfg.get("regions") or {}).items():
        if key not in regions:
            raise ValueError(f"地域 {key} は存在しません（入れ替えられるのは {' '.join(regions)}。地域は増やせません）")
        bad = set(over) - REGION_CONFIG_KEYS
        if bad:
            raise ValueError(f"regions.{key} に使えない項目があります: {' '.join(sorted(bad))}")
        r = dict(regions[key])
        r.update(over)
        if "center" in over:
            c = over["center"]
            if not (isinstance(c, (list, tuple)) and len(c) == 2 and all(isinstance(x, (int, float)) for x in c)):
                raise ValueError(f"regions.{key}.center は [経度, 緯度] で指定してください")
            r["center"] = tuple(float(x) for x in c)
        if "bbox" in over:
            r["bbox"] = _num4(over["bbox"], f"regions.{key}.bbox")
        if r["kind"] not in ("pc", "lcc"):
            raise ValueError(f"regions.{key}.kind は pc か lcc です")
        need = "width_deg" if r["kind"] == "pc" else "width_km"
        if not isinstance(r.get(need), (int, float)) or r[need] <= 0:
            raise ValueError(f"regions.{key}.{need} は正の数で指定してください")
        lon0, lon1, lat0, lat1 = r["bbox"]
        if not (lon0 < lon1 and lat0 < lat1):
            raise ValueError(f"regions.{key}.bbox は (東経の小,大, 北緯の小,大) の順で指定してください")
        lim = DATA_RANGE
        if lon0 < lim[0] or lon1 > lim[1] or lat0 < lim[2] or lat1 > lim[3]:
            raise ValueError(f"regions.{key}.bbox がデータ範囲（東経{lim[0]}〜{lim[1]}度・北緯{lim[2]}〜{lim[3]}度）の外です")
        if not isinstance(r.get("barb_n"), int) or r["barb_n"] < 4:
            raise ValueError(f"regions.{key}.barb_n は4以上の整数です")
        lz = tuple(r.get("label_zones", ()))
        for z in lz:
            if z not in known:
                raise ValueError(f"regions.{key}.label_zones の {z} は定義がありません")
        r["label_zones"] = lz
        new_regions[key] = r
    zones.update(new_zones)
    regions.update(new_regions)
    return sorted(new_regions)


def load_region_config(path=None):
    """設定ファイルがあれば読んで反映する。壊れていたら警告を出して無視する（アプリは止めない）。"""
    import json
    from pathlib import Path
    p = Path(path or os.environ.get("WFC_REGION_CONFIG") or Path(__file__).with_name("region_config.json"))
    if not p.exists():
        return []
    try:
        done = apply_region_config(json.loads(p.read_text(encoding="utf-8")))
    except (ValueError, OSError) as e:
        print(f"[警告] 地域の設定ファイル {p} を無視します: {e}", file=sys.stderr)
        return []
    print(f"地域の設定ファイル {p.name} を反映: {' '.join(done)}", file=sys.stderr)
    return done


load_region_config()


def regions_for(model):
    """そのモデルで作れる地域（地域の models 指定があればそのモデルだけ。無ければ全モデル共通）。"""
    return [k for k, v in REGIONS.items()
            if ("models" not in v or model in v["models"]) and model not in v.get("exclude", ())]


def make_projection(region):
    """地域の投影と、地図が画像いっぱいに収まる表示範囲（投影座標）を返す。"""
    r = REGIONS[region]
    lon0, lat0 = r["center"]
    if r["kind"] == "lcc":
        proj = ccrs.LambertConformal(central_longitude=lon0, central_latitude=lat0,
                                     standard_parallels=(30, 60))
        cx, cy = proj.transform_point(lon0, lat0, PC)
        w = r["width_km"] * 1000.0
        h = w / MAP_ASPECT
    else:
        proj = ccrs.PlateCarree()
        cx, cy = lon0, lat0
        w = r["width_deg"]
        h = w / MAP_ASPECT
    return proj, (cx - w / 2, cx + w / 2, cy - h / 2, cy + h / 2)


# ---------------------------------------------------------------- データ前処理
class View:
    """全球場を地域の切り出し範囲へ切り出し、等値線用に補間して返す。"""

    def __init__(self, F, region):
        r = REGIONS[region]
        lon0, lon1, lat0, lat1 = r["bbox"]
        ix = np.where((F["lons"] >= lon0) & (F["lons"] <= lon1))[0]
        iy = np.where((F["lats"] >= lat0) & (F["lats"] <= lat1))[0]
        self.sx, self.sy = slice(ix[0], ix[-1] + 1), slice(iy[0], iy[-1] + 1)
        self.lons, self.lats = F["lons"][self.sx], F["lats"][self.sy]
        self.z = r["zoom"]
        self.zones = [LABEL_ZONES[n] for n in r.get("label_zones", ())]   # ラベル重点域（lon/lat の箱）
        self.barb_n = r["barb_n"]
        nx, ny = len(self.lons), len(self.lats)
        nfx, nfy = (nx - 1) * self.z + 1, (ny - 1) * self.z + 1
        self._zf = (nfy / ny, nfx / nx)  # 出力形状を明示（端点が揃う）
        fx = np.linspace(self.lons[0], self.lons[-1], nfx)
        fy = np.linspace(self.lats[0], self.lats[-1], nfy)
        self.flon, self.flat = np.meshgrid(fx, fy)
        self.rlon, self.rlat = np.meshgrid(self.lons, self.lats)
        self.dx = float(self.lons[1] - self.lons[0])  # 元格子の間隔[度]（0.5 or 0.125）
        self.rmask = self.fmask = None  # 地面下マスク（set_level で設定）

    def xy(self, ax):
        """等値線・ハッチ用に、細かい格子の座標を地図の投影座標へ自前で変換して返す（結果は投影ごとに保持）。

        cartopy 0.26 の contourf(transform=PC) は帯の領域が地図全面に広がって描かれる不具合があるため、
        transform を使わず投影後の座標で描く（0.25 でも同じ結果）。"""
        key = id(ax.projection)
        if getattr(self, "_xy_key", None) != key:
            p = ax.projection.transform_points(PC, self.flon, self.flat)
            self._xy, self._xy_key = (p[..., 0], p[..., 1]), key
        return self._xy

    def set_level(self, F, level):
        """等圧面の図で、地表気圧が level より低い（=地面の下）領域をマスクする。None で解除。"""
        if level is None:
            self.rmask = self.fmask = None
            return
        under = (self.raw(F["sp"]) < level).astype(np.float32)
        self.rmask = under > 0.5
        self.fmask = zoom(under, self._zf, order=1) > 0.5

    def raw(self, a):
        """切り出しのみ（元の0.5°格子）"""
        return a[self.sy, self.sx]

    def fine(self, a, cropped=False):
        """切り出して3次補間で細かくした場（等値線・塗りつぶし用）。cropped=True なら切り出し済み"""
        z = zoom(a if cropped else self.raw(a), self._zf, order=3)
        return np.ma.masked_where(self.fmask, z) if self.fmask is not None else z


def dewpoint(t_c, rh):
    """気温[℃]・相対湿度[%] → 露点[℃]（Magnus式）"""
    rh = np.clip(rh, 1.0, 100.0)
    a, b = 17.62, 243.12
    g = np.log(rh / 100.0) + a * t_c / (b + t_c)
    return b * g / (a - g)


def vorticity(u, v, lats, lons):
    """相対渦度 [1e-6 /s]（球面格子の中心差分）"""
    R = 6.371e6
    la = np.deg2rad(lats)[:, None]
    dlam = np.deg2rad(lons[1] - lons[0])
    dphi = np.deg2rad(lats[1] - lats[0])
    cosp = np.cos(la)
    dvdx = np.gradient(v, axis=1) / (R * cosp * dlam)
    ducos = np.gradient(u * cosp, axis=0) / (R * cosp * dphi)
    return (dvdx - ducos) * 1e6


_THW_TABLES = {}


def _theta_w_to_tup(level_up):
    """湿潤断熱線（θw）上の level_up[hPa] の気温[K]を引く対応表（SSI用）。level_up ごとに一度だけ作る。"""
    if level_up not in _THW_TABLES:
        import metpy.calc as mpcalc
        from metpy.units import units
        thw = np.arange(240.0, 321.0, 1.0)
        tup = []
        for t in thw:
            r = mpcalc.moist_lapse(np.array([1000.0, float(level_up)]) * units.hPa, t * units.K)
            tup.append(float(r[-1].to("K").m))
        _THW_TABLES[level_up] = (thw, np.array(tup))
    return _THW_TABLES[level_up]


def ssi(F, lv_low=850, lv_up=500):
    """ショワルター安定指数 SSI = T(lv_up) − lv_low から持ち上げた気塊の気温。負で不安定。"""
    import metpy.calc as mpcalc
    from metpy.units import units
    d = F["p"][lv_low]
    td = np.minimum(dewpoint(d["t"], d["r"]), d["t"])
    thw = mpcalc.wet_bulb_potential_temperature(
        lv_low * units.hPa, d["t"] * units.degC, td * units.degC).to("K").m
    tp_up = np.interp(thw, *_theta_w_to_tup(lv_up))
    return (F["p"][lv_up]["t"] + 273.15) - tp_up


def ept(F, lv=850):
    """相当温位[K]"""
    import metpy.calc as mpcalc
    from metpy.units import units
    d = F["p"][lv]
    td = np.minimum(dewpoint(d["t"], d["r"]), d["t"])
    return mpcalc.equivalent_potential_temperature(
        lv * units.hPa, d["t"] * units.degC, td * units.degC).to("K").m


# ---------------------------------------------------------------- 描画部品
def lines(ax, V, a, levels, major=None, color="k", lw=0.8, lw_major=1.8, ls="-",
          label_levels=None, fmt="%d", fs=8, zone_labels=False):
    """細線＋太線(major)の等値線。label_levels の線にはラベルを付ける。
    zone_labels=True なら、地域の label_zones（LABEL_ZONES）の中を通る線に必ずラベルを1つ付ける。"""
    lv = np.array(levels, dtype=float)
    z = V.fine(a)
    if lv.min() > np.nanmax(z) or lv.max() < np.nanmin(z):
        return
    cs = ax.contour(*V.xy(ax), z, levels=lv, colors=color, linewidths=lw,
                    linestyles=ls, zorder=3)
    if major is not None and len(major):
        m = [x for x in major if np.nanmin(z) <= x <= np.nanmax(z)]
        if m:
            ax.contour(*V.xy(ax), z, levels=m, colors=color, linewidths=lw_major,
                       linestyles=ls, zorder=3)
    ll = label_levels if label_levels is not None else major
    if ll:
        ll = [x for x in ll if np.nanmin(z) <= x <= np.nanmax(z)]
        if ll:
            try:
                ax.clabel(cs, levels=ll, fmt=fmt, fontsize=fs, inline=True, inline_spacing=2)
            except Exception:
                pass
            if zone_labels and V.zones:
                _zone_labels(ax, V, cs, ll, fmt, fs, color)



def _zone_labels(ax, V, cs, label_levels, fmt, fs, color):
    """重点域の箱の中に、ラベルが1つも無い等値線へ手動でラベルを足す。
    箱の中を通る最長の区間の中ほどに置く（自動配置で付いたラベルが箱内にあれば足さない）。"""
    for (lo0, lo1, la0, la1) in V.zones:
        # 箱の4隅を投影して外接矩形にする（投影座標での箱）
        pts = ax.projection.transform_points(PC, np.array([lo0, lo1, lo1, lo0]), np.array([la0, la0, la1, la1]))
        x0, x1, y0, y1 = pts[:, 0].min(), pts[:, 0].max(), pts[:, 1].min(), pts[:, 1].max()
        have = [(round(float(c), 6), xy) for c, xy in zip(getattr(cs, "labelCValues", []), getattr(cs, "labelXYs", []))]
        for lvl, segs in zip(cs.levels, cs.allsegs):
            if not any(abs(lvl - x) < 1e-6 for x in label_levels):
                continue
            if any(abs(c - lvl) < 1e-6 and x0 <= xy[0] <= x1 and y0 <= xy[1] <= y1 for c, xy in have):
                continue   # 箱の中に自動のラベルがある
            best = None
            for seg in segs:
                inbox = (seg[:, 0] >= x0) & (seg[:, 0] <= x1) & (seg[:, 1] >= y0) & (seg[:, 1] <= y1)
                run = []
                for i, ok in enumerate(list(inbox) + [False]):   # 連続して箱の中にある区間に分ける
                    if ok:
                        run.append(i)
                    elif run:
                        if best is None or len(run) > best[0]:
                            best = (len(run), run[len(run) // 2], seg)
                        run = []
            if best is None or best[0] < 8:
                continue   # 短すぎる線は文字が入らない
            # clabel の2回目の呼び出しは不安定なので、文字を自分で置く（線の向きに回転・白い背景で線を隠す）
            seg, i = best[2], best[1]
            j0, j1 = max(i - 2, 0), min(i + 2, len(seg) - 1)
            d0, d1 = ax.transData.transform(seg[j0]), ax.transData.transform(seg[j1])
            ang = float(np.degrees(np.arctan2(d1[1] - d0[1], d1[0] - d0[0])))
            ang = (ang + 90) % 180 - 90   # 文字が逆さにならないよう -90〜90度に収める
            ax.text(seg[i][0], seg[i][1], fmt % lvl, fontsize=fs, color=color,
                    rotation=ang, rotation_mode="anchor", ha="center", va="center", zorder=5,
                    bbox=dict(boxstyle="square,pad=0.1", fc="white", ec="none"))


def hatch(ax, V, a, levels, hatches, color, zorder=2):
    """ハッチ（斜線・点）塗り。levels は境界、hatches は各区間のパターン。"""
    z = V.fine(a)
    with matplotlib.rc_context({"hatch.color": color, "hatch.linewidth": 0.8}):
        ax.contourf(*V.xy(ax), z, levels=levels, colors="none", hatches=hatches, zorder=zorder, extend="neither")


def fill(ax, V, a, levels, colors, zorder=1, extend="neither"):
    z = V.fine(a)
    ax.contourf(*V.xy(ax), z, levels=levels, colors=colors,
                zorder=zorder, extend=extend)


def barbs(ax, V, u, v, color, lw=0.7, length=5.2):
    """風矢羽（kt）。regrid_shape で間引く。"""
    uu, vv = V.raw(u) * KT, V.raw(v) * KT
    if V.rmask is not None:
        uu, vv = np.ma.masked_where(V.rmask, uu), np.ma.masked_where(V.rmask, vv)
    ax.barbs(V.rlon, V.rlat, uu, vv, transform=PC, regrid_shape=V.barb_n,
             length=length, linewidth=lw, color=color, zorder=5)


def extrema(ax, V, a, kind, win, color="k", fs=11, dec=0):
    """高気圧(H)・低気圧(L)のスタンプ。近接する重複は強い方だけ残す。
    win は 0.5°格子での格子点数。格子間隔が違えば度数が同じになるよう換算する。"""
    win = max(3, int(round(win * 0.5 / V.dx)))
    z = V.raw(a)
    if V.dx < 0.4:  # 細かい格子では小さな凹凸が極値になるため、3度程度に平滑化してから探す
        from scipy.ndimage import uniform_filter
        z = uniform_filter(z, size=max(3, int(round(1.5 / V.dx))), mode="nearest")
    filt = maximum_filter if kind == "H" else minimum_filter
    ys, xs = np.where(filt(z, size=win, mode="nearest") == z)
    mg = max(3, int(round(1.5 / V.dx)))  # 切り出し端から1.5度は除く
    cand = sorted(((z[j, i], i, j) for j, i in zip(ys, xs)
                   if mg < i < len(V.lons) - mg - 1 and mg < j < len(V.lats) - mg - 1),
                  reverse=(kind == "H"))
    ex = ax.get_extent()
    mx = (ex[1] - ex[0]) * 0.02  # 画面端から2%は除外
    my = (ex[3] - ex[2]) * 0.02
    chosen = []
    for val, i, j in cand:
        if any((i - ci) ** 2 + (j - cj) ** 2 < win ** 2 for _, ci, cj in chosen):
            continue
        px, py = ax.projection.transform_point(V.lons[i], V.lats[j], PC)
        if not (ex[0] + mx < px < ex[1] - mx and ex[2] + my < py < ex[3] - my):
            continue
        chosen.append((val, i, j))
        lo, la = V.lons[i], V.lats[j]
        ax.text(lo, la, kind, transform=PC, ha="center", va="center", fontsize=fs + 3,
                fontweight="bold", color=color, zorder=8)
        ax.text(lo, la - 0.9, f"{val:.{dec}f}", transform=PC, ha="center", va="top",
                fontsize=fs - 3, color=color, zorder=8)


def legend_box(ax, boxes, labels, title, center=False, rect=(0.724, 0.008, 0.272, 0.078)):
    """右下の凡例。boxes=[(facecolor, hatch, hatchcolor)...]、labels は境界値の文字列（len(boxes)+1）。
    title: 要素名と単位。rect: 凡例の位置 [x, y, 幅, 高さ]（軸座標）。2つ並べるときは左側の凡例をずらす。"""
    ia = ax.inset_axes(list(rect), transform=ax.transAxes, zorder=20)
    ia.set_xlim(0, 1)
    ia.set_ylim(0, 1)
    ia.set_xticks([])
    ia.set_yticks([])
    for s in ia.spines.values():
        s.set_linewidth(1.0)
    ia.set_facecolor("white")
    n = len(boxes)
    x0, x1 = 0.04, 0.96
    w = (x1 - x0) / n
    for k, (fc, ht, hc) in enumerate(boxes):
        # ハッチ色は edgecolor で決まるため、ハッチ用と枠線用の2枚を重ねる
        ia.add_patch(plt.Rectangle((x0 + k * w, 0.58), w, 0.32, facecolor=fc,
                                   edgecolor=hc or "k", linewidth=0, hatch=ht))
        ia.add_patch(plt.Rectangle((x0 + k * w, 0.58), w, 0.32, fill=False,
                                   edgecolor="k", linewidth=0.6))
    for k, lab in enumerate(labels):
        # center=True: 各ボックスの中央に区分名を書く（日本語は和文フォントへフォールバック）
        ia.text(x0 + (k + 0.5 if center else k) * w, 0.42, lab, ha="center", va="center", fontsize=7,
                family=["Hiragino Sans", "Noto Sans CJK JP", "Arial Unicode MS", "DejaVu Sans"])
    ia.text(0.5, 0.15, title, ha="center", va="center", fontsize=8, fontweight="bold",
            family=["Hiragino Sans", "Noto Sans CJK JP", "Arial Unicode MS", "DejaVu Sans"])


# ---------------------------------------------------------------- 各図の描画
def chart_surf(ax, V, F, ctx):
    P = F["msl"]
    V.set_level(F, None)
    boxes = labels = None
    rr = F.get("rr")
    if rr is not None:
        cols = ["#c4ecff", "#9be89b", "#3fc43f", "#ffe84a", "#ff9f1c", "#ff2a1a"]
        fill(ax, V, rr, [0.1, 1, 2, 5, 10, 20, 50], cols, extend="max")
        boxes = [(c, None, None) for c in cols]
        labels = ["0.1", "1", "2", "5", "10", "20", "50"]
        ctx["title"] = ("RR1" if F["rr_h"] == 1 else f"RR{F['rr_h']}h") + ",PseaSURF,WindSURF"
    else:
        ctx["title"] = "PseaSURF,WindSURF"
    lines(ax, V, P, np.arange(900, 1060, 4), major=list(range(900, 1060, 20)),
          fmt="%d", fs=8)
    extrema(ax, V, P, "H", 13, color="#1030c0")
    extrema(ax, V, P, "L", 13, color="#c01010")
    barbs(ax, V, F["u10"], F["v10"], "red")
    if boxes:
        legend_box(ax, boxes, labels, "降水量 (mm/h)")


def chart_tenki(ax, V, F, ctx):
    """天気（雲量・降水の色分け）＋ 海面気圧 ＋ 地上風（アンサンブル平均場）"""
    V.set_level(F, None)
    # 全雲量: 晴(白) / 薄曇(淡黄) / 曇(灰)。降水があれば緑
    fill(ax, V, F["tcc"], [-1, 30, 70, 101], ["#ffffff", "#fff3b0", "#d9d9d9"])
    ax.contour(*V.xy(ax), V.fine(F["tcc"]), levels=[30, 70], colors="#e0a030",
               linewidths=0.6, zorder=2)
    if F.get("rr") is not None:
        thr = 0.5 if F["rr_h"] == 1 else 0.2   # 1時間降水0.5mm / 6時間平均0.2mm/h 以上を雨とみなす
        ax.contourf(*V.xy(ax), V.fine(F["rr"]), levels=[thr, 1e4], colors=["#22cc22"], zorder=2)
    lines(ax, V, F["msl"], np.arange(900, 1060, 4), major=list(range(900, 1060, 20)), fmt="%d", fs=8)
    extrema(ax, V, F["msl"], "H", 13, color="#1030c0")
    extrema(ax, V, F["msl"], "L", 13, color="#c01010")
    barbs(ax, V, F["u10"], F["v10"], "red")
    ctx["title"] = "TENKI,PseaSURF,WindSURF"
    legend_box(ax, [("#ffffff", None, None), ("#fff3b0", None, None), ("#d9d9d9", None, None),
                    ("#22cc22", None, None)],
               ["晴", "薄曇", "曇", "雨"], "天気", center=True)


def chart_z500(ax, V, F, ctx):
    d = F["p"][500]
    V.set_level(F, 500)
    zeta = vorticity(d["u"], d["v"], F["lats"], F["lons"])
    ctx["title"] = "Z500,Vor500"
    vf = V.fine(zeta)
    ax.contour(*V.xy(ax), vf, levels=np.arange(-200, 900, 40), colors="#e8890c",
               linewidths=0.8, zorder=2)
    with matplotlib.rc_context({"hatch.color": "#e8890c", "hatch.linewidth": 0.9}):
        ax.contourf(*V.xy(ax), vf, levels=[40, 1e4], colors="none", hatches=["////"], zorder=2)
    lines(ax, V, d["gh"], np.arange(4800, 6200, 60), major=list(range(4800, 6200, 300)),
          fmt="%d", fs=8)
    extrema(ax, V, d["gh"], "L", 11, color="#c01010")
    legend_box(ax, [("white", None, None)] * 4 + [("white", "////", "#e8890c")] * 5,
               ["-200", "-120", "-80", "-40", "0", "40", "120", "200", "400", "900"], "渦度 ($10^{-6}$/s)")


# ジェット図の気圧面ごとの設定: gh=等高度線の範囲[m]（120m毎・600m毎に太線）、spd=風速の塗りの区切り[kt]
# ジェット図の高度の等値線の範囲[m]
_JET = {
    300: dict(gh=(8400, 10000)),
    200: dict(gh=(10800, 12600)),
}


def jet_axis(ax, V, d, vmin=80, color="#c00000"):
    """ジェット軸: 風向に直交する方向で風速が極大になる線（vmin[kt]以上）を太線と矢印で描く。自動判定なので分岐部では途切れることがある。"""
    step = V.dx / V.z                                  # 補間後の格子間隔[度]
    sigma = 1.0 / step                                 # 細かい凹凸を除くため約1度で平滑化
    u = gaussian_filter(np.ma.getdata(V.fine(d["u"])), sigma)
    v = gaussian_filter(np.ma.getdata(V.fine(d["v"])), sigma)
    spd = np.maximum(np.hypot(u, v), 1e-6)
    coslat = np.cos(np.deg2rad(V.flat))
    nx, ny = -v / spd, u / spd                         # 風向に直交する単位ベクトル
    gy, gx = np.gradient(spd, step)
    g = gx / coslat * nx + gy * ny                     # 直交方向の傾き（0の線が軸の候補）
    hy, hx = np.gradient(g, step)
    curv = hx / coslat * nx + hy * ny                  # 負なら極大
    g = np.ma.masked_where((curv >= 0) | (spd * KT < vmin), g)
    X, Y = V.xy(ax)
    cs = ax.contour(X, Y, g, levels=[0], colors="none")
    segs = list(cs.allsegs[0])
    cs.remove()
    x0, x1 = ax.get_xlim()
    gap = (x1 - x0) * 0.16                             # 矢印の間隔
    for seg in segs:
        if len(seg) < 3:
            continue
        dist = np.r_[0, np.cumsum(np.hypot(*np.diff(seg, axis=0).T))]
        if dist[-1] < (x1 - x0) * 0.08:                # 短い切れ端は描かない
            continue
        ax.plot(seg[:, 0], seg[:, 1], color=color, lw=3.2, zorder=6)
        for p in np.arange((dist[-1] % gap) / 2, dist[-1], gap):
            i = min(max(np.searchsorted(dist, p), 1), len(seg) - 2)
            a, b = seg[i - 1], seg[i + 1]
            k = np.unravel_index(np.argmin((X - seg[i, 0]) ** 2 + (Y - seg[i, 1]) ** 2), X.shape)
            # 矢印は風下を向ける（線の向きと風（投影後）の向きが逆なら入れ替える）
            here = ax.projection.transform_point(V.flon[k], V.flat[k], PC)
            down = ax.projection.transform_point(V.flon[k] + 0.1 * u[k] / spd[k] / coslat[k],
                                                 V.flat[k] + 0.1 * v[k] / spd[k], PC)
            if np.dot(b - a, np.subtract(down, here)) < 0:
                a, b = b, a
            ax.annotate("", xy=b, xytext=a, zorder=7,
                        arrowprops=dict(arrowstyle="-|>", color=color, mutation_scale=20, lw=0))


def chart_jet300(ax, V, F, ctx):
    """300hPa: -30℃以下の寒気を青紫、80kt以上の風速を200hPaと同じ暖色で塗る。
    気温は-30℃が紫の太線・その他は6℃毎の青破線、等風速線は60ktから20kt毎、ほかに高度・風・ジェット軸（80kt以上）。"""
    d = F["p"][300]
    V.set_level(F, 300)
    spd = np.hypot(d["u"], d["v"]) * KT
    t = d["t"]
    cold = ["#b7a9e6", "#b4c8f4", "#c4dbf8", "#d3eafd"]          # -48未満 / -42 / -36 / -30℃まで
    warm = ["#ffd45c", "#ffab3d", "#ff7f2a", "#ee4f2e", "#b81d45"]  # 80 / 100 / 120 / 140 / 160kt以上
    fill(ax, V, t, [-90, -48, -42, -36, -30], cold)
    fill(ax, V, spd, [80, 100, 120, 140, 160, 1000], warm, zorder=1.5)  # 強風域は気温の塗りより上
    iso = [60, 80, 100, 120, 140, 160]
    lines(ax, V, spd, iso, color="#c25e00", lw=1.0, label_levels=iso)
    tl = list(range(-66, -17, 6))
    lines(ax, V, t, tl, color="#0b3cc1", lw=0.9, ls="--", label_levels=tl, fs=9)
    lines(ax, V, t, [-30], color="#7a00b8", lw=3.0, label_levels=[-30], fs=11)
    g0, g1 = _JET[300]["gh"]
    lines(ax, V, d["gh"], np.arange(g0, g1, 120), major=list(range(g0, g1, 600)),
          lw=0.9, lw_major=1.8, label_levels=list(range(g0, g1, 240)))
    barbs(ax, V, d["u"], d["v"], "#555555", lw=0.55, length=4.6)
    jet_axis(ax, V, d, vmin=80)
    ctx["title"] = "Z300,T300,Wind300,JetAxis"
    # 凡例は気温（左）と風速（右）を分ける
    legend_box(ax, [(c, None, None) for c in cold], ["", "-48", "-42", "-36", "-30"], "気温 (℃)", rect=(0.462, 0.008, 0.262, 0.078))
    legend_box(ax, [(c, None, None) for c in warm], ["80", "100", "120", "140", "160", ""], "風速 (kt)", rect=(0.734, 0.008, 0.262, 0.078))


def chart_jet200(ax, V, F, ctx):
    """200hPa: 風速の塗り（黄→赤・60ktから20kt毎）・等風速線・高度・風・ジェット軸（気温は描かない）"""
    d = F["p"][200]
    V.set_level(F, 200)
    spd = np.hypot(d["u"], d["v"]) * KT
    lv = [60, 80, 100, 120, 140, 160, 1000]
    cols = ["#fff3a8", "#ffd45c", "#ffab3d", "#ff7f2a", "#ee4f2e", "#b81d45"]
    fill(ax, V, spd, lv, cols)
    lines(ax, V, spd, [20, 40, *lv[:-1]], color="#555555", lw=0.6, ls="--", label_levels=[20, 40, 80, 120, 160])
    g0, g1 = _JET[200]["gh"]
    lines(ax, V, d["gh"], np.arange(g0, g1, 120), major=list(range(g0, g1, 600)),
          lw=1.2, lw_major=2.2, label_levels=list(range(g0, g1, 240)))
    barbs(ax, V, d["u"], d["v"], "#444444", lw=0.6, length=4.8)
    jet_axis(ax, V, d)
    ctx["title"] = "ISOTACH200,Z200,Wind200,JetAxis"
    legend_box(ax, [(c, None, None) for c in cols], [str(x) for x in lv[:-1]] + [""], "風速 (kt)")


def _chart_tdep(ax, V, F, ctx, lv, tstep=3, fs=8):
    """850/925hPa: 気温・湿数・風。tstep: 気温の等値線の間隔[℃]、fs: 気温ラベルの文字サイズ（東シナ海には必ずラベルを付ける）"""
    d = F["p"][lv]
    V.set_level(F, lv)
    ttd = np.maximum(d["t"] - dewpoint(d["t"], d["r"]), 0.0)  # 飽和付近の-1e-6程度の負値を0に（等値線の穴を防ぐ）
    BL = "#3a6fd8"
    hatch(ax, V, ttd, [-0.1, 1.5, 3], ["\\\\\\\\\\\\", "\\\\\\\\"], BL)
    hatch(ax, V, ttd, [3, 6], ["////"], "#8a8a8a")
    ax.contour(*V.xy(ax), V.fine(ttd), levels=[3], colors=BL, linewidths=0.8,
               linestyles="--", zorder=3)
    tl = list(range(-60, 46, tstep))
    lines(ax, V, d["t"], tl, major=None, color="red", lw=1.1,
          ls="--", label_levels=tl, fmt="%d", fs=fs, zone_labels=True)
    barbs(ax, V, d["u"], d["v"], "red")
    ctx["title"] = f"TTD{lv},T{lv},Wind{lv}"
    legend_box(ax, [("white", "\\\\\\\\\\\\", BL), ("white", "\\\\\\\\", BL),
                    ("white", "////", "#8a8a8a"), ("white", None, None)],
               ["0", "1.5", "3", "6", "12"], "湿数 (℃)")


def chart_t850(ax, V, F, ctx):
    _chart_tdep(ax, V, F, ctx, 850, tstep=3, fs=12)


def chart_t925(ax, V, F, ctx):
    _chart_tdep(ax, V, F, ctx, 925, tstep=2, fs=12)


def chart_t500(ax, V, F, ctx):
    _chart_tdep(ax, V, F, ctx, 500)


def chart_t300(ax, V, F, ctx):
    _chart_tdep(ax, V, F, ctx, 300)


def chart_t700(ax, V, F, ctx):
    d = F["p"][700]
    V.set_level(F, 700)
    RD = "#e03030"
    ttd = np.maximum(d["t"] - dewpoint(d["t"], d["r"]), 0.0)
    # 湿数の塗り（気象庁の天気図に倣う）: 湿り=緑（0〜1/1〜3℃）、3〜15℃は塗らず、乾燥=黄〜橙（15〜25/25〜35/35℃以上）
    TC = ["#2fa02f", "#a8e0a8", "white", "#fff3a0", "#ffc94a", "#f0a020"]
    TL = [-0.1, 1, 3, 15, 25, 35, 200]
    fill(ax, V, ttd, TL, TC)
    hatch(ax, V, d["w"], [-1000, -70, -30, -10], ["OO", "oo", ".."], RD)
    lines(ax, V, d["t"], np.arange(-40, 30, 2), color="red", lw=1.1,
          label_levels=list(range(-30, 30, 2)), fmt="%d", fs=8)
    barbs(ax, V, d["u"], d["v"], "red")
    ctx["title"] = "TTD700,OMG,T700,Wind700"
    legend_box(ax, [("white", "OO", RD), ("white", "oo", RD), ("white", "..", RD)],
               ["", "-70", "-30", "-10"], "上昇流 (hPa/h)")
    legend_box(ax, [(c, None, None) for c in TC], ["0", "1", "3", "15", "25", "35"], "湿数 (℃)",
               rect=(0.40, 0.008, 0.31, 0.078))          # 湿数（TTD）の凡例を、上昇流の凡例の左隣に


def chart_ept850(ax, V, F, ctx):
    """850hPa 相当温位（EPT）と風。アンサンブル平均場（気温・湿度）から計算。SSIは描かない。"""
    d = F["p"][850]
    V.set_level(F, 850)
    e = ept(F)
    lines(ax, V, e, np.arange(240, 390, 3), color="#9b30d9", lw=1.0, lw_major=2.0,
          major=list(range(240, 390, 9)), label_levels=list(range(240, 390, 9)), fmt="%d", fs=8)
    barbs(ax, V, d["u"], d["v"], "red")
    ctx["title"] = "Wind850,EPT"


CHARTS = {
    # 並びは 高層→地上（画面のタブ・manifestの図種順はこの順）。追加するときも高度順の位置に入れる
    # levels: 必要な気圧面（F["p"] に全部あるときだけ作る）。regions: 作る地域を限る（容量のため。省略=全地域）
    "jet300": dict(label="300hPa（寒気・ジェット軸・風）", fn=chart_jet300, levels=[300]),
    "jet200": dict(label="200hPa（ジェット軸・風速・風）", fn=chart_jet200, levels=[200], regions=("japan", "asia")),   # 週間用のジェットは300hPaが主。200hPaは日本周辺・東アジア
    "t300": dict(label="300hPa（気温・湿数・風）", fn=chart_t300, levels=[300], regions=("japan", "asia")),
    "z500": dict(label="500hPa（高度・渦度）", fn=chart_z500, levels=[500]),
    "t500": dict(label="500hPa（気温・湿数・風）", fn=chart_t500, levels=[500]),
    "t700": dict(label="700hPa（上昇流・気温・湿数）", fn=chart_t700, levels=[700]),
    "t850": dict(label="850hPa（気温・湿数・風）", fn=chart_t850, levels=[850]),
    "ept850": dict(label="850hPa（相当温位・風）", fn=chart_ept850, levels=[850]),
    "t925": dict(label="925hPa（気温・湿数・風）", fn=chart_t925, levels=[925]),
    "tenki": dict(label="地上（天気・気圧・風）", fn=chart_tenki, levels=[]),
    "surf": dict(label="地上（気圧・風・降水）", fn=chart_surf, levels=[]),
}


def charts_for(F):
    """F に必要な気圧面が揃っている図種を（定義順に）返す。"""
    have = set(F["p"])
    return [k for k, v in CHARTS.items() if set(v.get("levels", [])) <= have]


def regions_of(chart):
    """その図種を作る地域（regions 指定があればそれだけ）。"""
    r = CHARTS[chart].get("regions")
    return [k for k in REGIONS if r is None or k in r]


# ---------------------------------------------------------------- 海岸線・国境（地域ごとに一度だけ投影）
_BASE_CACHE = {}


def base_lines(region, proj):
    """海岸線・国境を地域の範囲で切り出して投影した線分リスト（coast, border）を返す。"""
    if region in _BASE_CACHE:
        return _BASE_CACHE[region]
    from shapely.geometry import box
    r = REGIONS[region]
    lon0, lon1, lat0, lat1 = r["bbox"]
    clip = box(lon0, lat0, lon1, lat1)

    def project(feature):
        segs = []
        for g in feature.geometries():
            g = g.intersection(clip)
            if g.is_empty:
                continue
            pg = proj.project_geometry(g, PC)
            for part in getattr(pg, "geoms", [pg]):
                if part.geom_type == "LineString":
                    segs.append(np.asarray(part.coords))
        return segs

    coast = project(cfeature.COASTLINE.with_scale(r["coast"]))
    border = project(cfeature.NaturalEarthFeature("cultural", "admin_0_boundary_lines_land", "50m"))
    _BASE_CACHE[region] = (coast, border)
    return coast, border


def warm_up():
    """全地域の海岸線・国境（Natural Earth）を先に読み込む。

    並列に作図する前にメインプロセスで呼ぶ。初回は cartopy がデータをダウンロードするため、複数プロセスが同時に
    読み込むと、書きかけのファイルを別のプロセスが読んで落ちる（Actions の初回実行で発生: struct.error）。"""
    for region in REGIONS:
        proj, _ = make_projection(region)
        base_lines(region, proj)


# ---------------------------------------------------------------- 枠・見出し
def _caption(fig, parts, y, fw=None, fh=None):
    """色の違う文字を横に並べる（実際の描画幅で位置を決める）。fw: 図の幅[インチ]（省略時は FIG_W）。"""
    r = fig.canvas.get_renderer()
    fw = fw or FIG_W
    x = 4 / (fw * DPI)
    for text, color, fs in parts:
        t = fig.text(x, y, text, color=color, fontsize=fs, family="serif",
                     va="center", ha="left")
        bb = t.get_window_extent(r)
        x += bb.width / (fw * DPI) + 8 / (fw * DPI)


def render_chart(chart, region, F, init, ft, outpath, model="", quantize=True):
    """1枚描画して outpath に保存する。init は UTC の datetime。"""
    proj, extent = make_projection(region)
    V = View(F, region)
    fig = plt.figure(figsize=(FIG_W, FIG_H), dpi=DPI)
    ax = fig.add_axes(MAP_RECT, projection=proj)
    ax.set_extent(extent, crs=proj)

    coast, border = base_lines(region, proj)
    ax.add_collection(LineCollection(coast, colors="k", linewidths=0.8, zorder=4))
    ax.add_collection(LineCollection(border, colors="#555555", linewidths=0.4, zorder=4))
    gl = ax.gridlines(crs=PC, draw_labels=False, linewidth=0.7, color="k", alpha=1.0,
                      xlocs=np.arange(-180, 361, 10), ylocs=np.arange(-80, 91, 10))
    gl.set_zorder(4)
    for s in ax.spines.values():
        s.set_edgecolor("#1010e0")
        s.set_linewidth(2.5)

    ctx = dict(ft=ft, title=chart)
    CHARTS[chart]["fn"](ax, V, F, ctx)

    valid = init + timedelta(hours=ft)
    jst = valid + timedelta(hours=9)
    ax.text(0.02, 0.975, f"{valid:%d %H}", transform=ax.transAxes, fontsize=27, family="serif",
            color="#5a3410", va="top", zorder=30)
    ax.text(0.145, 0.955, "UTC", transform=ax.transAxes, fontsize=9,
            family="serif", color="#5a3410", va="top", zorder=30)
    ax.text(0.985, 0.975, f"{jst:%d %H}", transform=ax.transAxes, fontsize=27,
            family="serif", color="red", va="top", ha="right", zorder=30)
    ax.text(0.985, 0.915, "JST", transform=ax.transAxes, fontsize=9, family="serif",
            color="red", va="top", ha="right", zorder=30)
    stamp = f"ANAL:{valid:%Y/%m/%d %H:%M}" if F.get("no_cloud") else f"INIT:{init:%m/%d %H:%M}"   # 解析値(JRA-55)は解析時刻を年つきで出す（昔の日付のため）
    ax.text(0.006, 0.012, f"{model} {stamp}(UTC)".strip(), transform=ax.transAxes, fontsize=10,
            color="k", va="bottom", zorder=30)

    _caption(fig, [(f"{init:%d%H}", "#1010e0", 17), (f"<{ft}>", "#d020d0", 17),
                   (ctx["title"], "#7a5a30", 17)], y=21 / 760)
    # 画像だけが共有されても分かるよう、下の帯の右端に注意書きを入れる（公式予報ではない）
    fig.text(0.995, 21 / 760, "公式予報ではありません", color="#555555", fontsize=10,
             family=["Hiragino Sans", "Noto Sans CJK JP", "Arial Unicode MS", "DejaVu Sans"], va="center", ha="right")
    fig.savefig(outpath, dpi=DPI)
    plt.close(fig)
    if quantize:
        _quantize_png(outpath)


def _quantize_png(path):
    """PNGを256色パレットへ減色して容量を約1/3にする（線画・塗り主体なので見た目はほぼ変わらない）。"""
    try:
        from PIL import Image
    except ImportError:
        return
    im = Image.open(path).convert("RGB")
    im.quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE).save(path, optimize=True)
