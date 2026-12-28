#!/usr/bin/env python3
"""Auto-test: связка CPM + Wildfire's Gender + cpm-fgm-compat.

Два режима:
  python3 check_cpm_fgm_compat.py            # офлайн: pack.json -> jar'ы -> метаданные -> миксин-цель
  python3 check_cpm_fgm_compat.py --log F    # рантайм: разбор latest.log клиентской сборки

Выход: печатает таблицу PASS/FAIL, exit 1 если хоть одна проверка упала.
Зависимости: только stdlib. Тянуть jar'ы можно как с GitHub raw (как это делает
лаунчер), так и из локальной папки mods/ (--local).

Режим --server: сверяет pack.json с сервером (~/mc/data/mods) по SSH.
  side=both   -> MUST быть на сервере и sha1 совпадать (иначе FAIL — как с CPM)
  side=client -> на сервере не обязателен (если стоит — INFO: серверный sync)
Переменные: HC_SSH_HOST (default albert@192.168.1.149), HC_SSH_KEY (default ~/.ssh/id_ed25519).
"""
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

BASE = "https://github.com/albert-moskow/Homecraft/raw/main/"
TARGETS = {
    "cpm": "mods/CustomPlayerModels-1.21-0.6.28a.jar",
    "wildfire_gender": "mods/wildfires-gender.jar",
    "fgm_cpm_compat": "mods/cpm-fgm-compat-0.1.2-mc1.21-1.21.1-neoforge.jar",
}
MC_VERSION = "1.21.1"
NEOFORGE = "21.1.268"

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(("PASS" if ok else "FAIL") + "  " + name + ("  — " + detail if detail else ""))


# ---------- простые распенсеры без внешних зависимостей ----------

def parse_mods_toml(text):
    """Минимальный разбор neoforge.mods.toml: [[mods]] и [[dependencies.<id>]]."""
    mods, deps = [], []
    section = None
    cur = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        m = re.match(r"\[\[(mods|dependencies\.\w+)\]\]", line)
        if m:
            name = m.group(1)
            if name == "mods":
                cur = {}
                mods.append(cur)
            else:
                cur = {}
                deps.append(cur)
            continue
        if cur is None or not line:
            continue
        kv = re.match(r'(\w+)\s*=\s*"([^"]*)"', line)
        if kv:
            cur[kv.group(1)] = kv.group(2)
    return mods, deps


def vkey(v):
    """Ключ сортировки версии: '0.6.28a' -> (0,6,28,'a'), '21.1.268' -> (21,1,268,'')."""
    parts = re.findall(r"\d+|[A-Za-z]+", v)
    return tuple(int(p) if p.isdigit() else p for p in parts)


def range_contains(spec, version):
    """Версионный диапазонFML: '[3.2.2]' — точная, '[a,b)' — от-до, '[a,)' — минимум,
    '[1.21],[1.21.1]' — объединение; закрывающая скобка ']' или ')'."""
    v = vkey(version)
    matched = False
    for rng in re.findall(r"\[([^\]\)]*)[\]\)]", spec):
        matched = True
        lo, hi = (rng.split(",", 1) + [""])[:2] if "," in rng else (rng, None)
        if lo.strip() and v < vkey(lo.strip()):
            continue
        if hi and hi.strip() and hi.strip() not in (")", "]") and v >= vkey(hi.strip()):
            continue
        return True
    return False  # ни один range не совпал (или spec пустой)


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "homecraft-pack-test"})
    return urllib.request.urlopen(req, timeout=60).read()


def load_jar_bytes(path_or_url, local_dir=None):
    if local_dir:
        return (Path(local_dir) / path_or_url.split("/")[-1]).read_bytes()
    return fetch(BASE + path_or_url)


def jar_read(zf, name):
    return zf.read(name).decode("utf-8", "replace")


# ---------- основная офлайн-проверка ----------

def main_offline(local_dir=None):
    pack = json.loads(fetch(BASE + "pack.json"))
    check("pack.json читается с GitHub", True, "version " + pack["version"])

    by_path = {f["path"]: f for f in pack["files"]}
    jars = {}
    for modid, path in TARGETS.items():
        entry = by_path.get(path)
        if not entry:
            check(f"{modid}: запись в pack.json", False, path + " отсутствует")
            continue
        data = load_jar_bytes(path, local_dir)
        sha = hashlib.sha1(data).hexdigest()
        ok = sha == entry["sha1"] and len(data) == entry["size"]
        check(f"{modid}: jar по pack.json (sha1+size)", ok, f"{len(data)}B {sha[:12]}")
        jars[modid] = zipfile.ZipFile(io.BytesIO(data))

    if len(jars) < 3:
        return 1

    # метаданные каждого мода
    meta = {}
    for modid, zf in jars.items():
        toml_name = next(n for n in zf.namelist() if n.endswith("mods.toml"))
        mods, deps = parse_mods_toml(jar_read(zf, toml_name))
        meta[modid] = (mods[0], deps)
        check(f"{modid}: mods.toml найден", True, f"{mods[0].get('modId')} {mods[0].get('version')}")

    # MC/NeoForge range у каждого мода живёт в его [[dependencies.<modid>]], не в [[mods]]
    for modid, (m, deps) in meta.items():
        dmap = {d.get("modId"): d for d in deps}
        mc_rng = dmap.get("minecraft", {}).get("versionRange")
        nf_rng = dmap.get("neoforge", {}).get("versionRange")
        check(f"{modid}: MC {MC_VERSION} в deps.range", bool(mc_rng) and range_contains(mc_rng, MC_VERSION),
              mc_rng or "не объявлена")
        check(f"{modid}: NeoForge {NEOFORGE} в deps.range", bool(nf_rng) and range_contains(nf_rng, NEOFORGE),
              nf_rng or "не объявлена")

    cpm_ver = meta["cpm"][0]["version"]
    gen_ver = meta["wildfire_gender"][0]["version"]
    check("CPM ровно 0.6.28a (требование компата)", cpm_ver == "0.6.28a", cpm_ver)
    check("Gender ровно 3.2.2 (требование компата)", gen_ver == "3.2.2", gen_ver)

    _, cdeps = meta["fgm_cpm_compat"]
    for dep in cdeps:
        did = dep.get("modId")
        rng = dep.get("versionRange", "")
        if did == "minecraft":
            check("compat: MC range покрывает " + MC_VERSION, range_contains(rng, MC_VERSION), rng)
        elif did == "neoforge":
            check(f"compat: NeoForge {NEOFORGE} в range", range_contains(rng, NEOFORGE), rng)
        elif did == "cpm":
            check("compat: cpm " + cpm_ver + " в range " + rng, range_contains(rng, cpm_ver), rng)
        elif did == "wildfire_gender":
            check("compat: wildfire_gender " + gen_ver + " в range " + rng, range_contains(rng, gen_ver), rng)

    # миксин: цель должна существовать в jar gender
    compat = jars["fgm_cpm_compat"]
    cfg = json.loads(jar_read(compat, "fgm_cpm_compat.mixins.json"))
    mixin_classes = cfg.get("client", []) or cfg.get("mixins", [])
    pkg = cfg.get("package", "")
    for mx in mixin_classes:
        cls_path = pkg.replace(".", "/") + "/" + mx + ".class"
        data = compat.read(cls_path)
        cand = re.findall(rb"[\w/$.]*wildfire[\w/$.]*", data)
        paths = {c.decode().strip("L;").replace(".", "/") for c in cand}
        target = next((t for t in sorted(paths) if "/render/" in t and t.endswith("GenderLayer")),
                      sorted(paths)[0] if paths else "")
        target = target + ".class" if target else ""
        ok = bool(target) and target in jars["wildfire_gender"].namelist()
        check(f"миксин {mx}: цель есть в gender jar", ok, target or "не найдена")

    # контракт переключения текстуры: компат обязан подменять getBreastTexture на CPM-текстуру,
    # а gender обязан иметь точку хука getBreastTexture (иначе грудь всегда с ванильного скина Alex/Steve)
    m0 = mixin_classes[0] if mixin_classes else "GenderLayerMixin"
    mstr = re.findall(rb"[\x20-\x7e]{4,}", compat.read(pkg.replace(".", "/") + "/" + m0 + ".class"))
    ms = {s.decode() for s in mstr}
    check("компат: getBreastTexture подменяется", any("getBreastTexture" in s for s in ms))
    check("компат: детект CPM-текстуры (dynamic/cpm_)", any("dynamic/cpm_" in s for s in ms))

    gdata = jars["wildfire_gender"].read("com/wildfire/render/GenderLayer.class")
    gstr = {s.decode() for s in re.findall(rb"[\x20-\x7e]{4,}", gdata)}
    check("gender: хук getBreastTexture существует", any("getBreastTexture" in s for s in gstr))
    check("gender: фолбэк — PlayerSkin (ваниль Alex/Steve)", any(s == "getSkin" or "PlayerSkin" in s for s in gstr))

    # компат-поля в GenderLayer-миксине ссылаются на CPM-скин: CPM jar должен содержать skin-механику
    cpm_names = jars["cpm"].namelist()
    has_skin = any("SkinManager" in n or "skins" in n.lower() for n in cpm_names)
    check("CPM jar содержит skin-механику", has_skin, "")

    failed = [r for r in results if not r[1]]
    print("\nИТОГ: " + ("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ" if not failed else f"ПРОВАЛЕНО: {len(failed)}"))
    return 0 if not failed else 1


# ---------- рантайм-проверка по логу клиента ----------

def main_log(path):
    log = Path(path).read_text("utf-8", "replace")
    for modid in TARGETS:
        ok = modid in log or ("fgm_cpm_compat" in log if modid == "fgm_cpm_compat" else False)
        check(f"лог: мод {modid} загружался", ok)
    fail_pat = re.compile(
        r"MixinApplyError|failed to apply|not applied|Critical failure|"
        r"MixinTargetNotFound|fgm_cpm_compat.*(error|fail|warn)", re.I)
    bad = fail_pat.findall(log)
    check("лог: нет ошибок миксина/компата", not bad, "; ".join(bad[:3]))
    failed = [r for r in results if not r[1]]
    print("\nИТОГ: " + ("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ" if not failed else f"ПРОВАЛЕНО: {len(failed)}"))
    return 0 if not failed else 1


# ---------- серверный режим: pack.json vs ~/mc/data/mods ----------

def main_server():
    pack = json.loads(fetch(BASE + "pack.json"))
    check("pack.json читается с GitHub", True, "version " + pack["version"])

    host = os.environ.get("HC_SSH_HOST", "albert@192.168.1.149")
    key = os.environ.get("HC_SSH_KEY", os.path.expanduser("~/.ssh/id_ed25519"))
    cmd = ["ssh", "-i", key, "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=10", host,
           "cd ~/mc/data/mods && sha1sum *.jar 2>/dev/null"]
    try:
        out = subprocess.check_output(cmd, timeout=60).decode()
    except Exception as e:
        check("SSH до сервера", False, str(e)[:100])
        return 1
    remote = {}
    for line in out.splitlines():
        sha, _, name = line.partition("  ")
        if sha and name.strip():
            remote[Path(name.strip()).name] = sha
    check("SSH до сервера", True, f"на сервере {len(remote)} jar")

    local_mods = {}
    for f in pack["files"]:
        if f["path"].startswith("mods/"):
            local_mods[f["path"]] = f
    mods_path = Path(__file__).resolve().parent.parent / "mods"

    for path, entry in sorted(local_mods.items()):
        name = path.split("/")[-1]
        side = entry.get("side", "both")
        if side == "both":
            if name not in remote:
                check(f"server: {name} (side=both)", False, "нет в ~/mc/data/mods — сервер не синхронизирует")
            elif remote[name] == entry["sha1"]:
                check(f"server: {name} (side=both)", True, "sha1 совпал")
            else:
                check(f"server: {name} (side=both)", False, "sha1 на сервере отличается")
        else:
            where = "на сервере (для sync)" if name in remote else "только клиент (по pack.json)"
            check(f"server: {name} (side={side})", True, where)

    # Android-раздача (AutoModpack): моды связки обязаны быть в automodpack-content.json
    # с совпадающими sha1 — иначе у Android-игроков несинхрон моделей / «грудь с Alex».
    android_expect = {}
    for path, entry in local_mods.items():
        name = path.split("/")[-1]
        if name in ("CustomPlayerModels-1.21-0.6.28a.jar", "wildfires-gender.jar",
                    "cpm-fgm-compat-0.1.2-mc1.21-1.21.1-neoforge.jar"):
            android_expect[name] = entry["sha1"]
    try:
        raw = subprocess.check_output(
            ["ssh", "-i", key, "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=10", host,
             "cat ~/mc/data/automodpack/host-modpack/automodpack-content.json"], timeout=60).decode()
        dist = {Path(e["file"]).name: e["sha1"] for e in json.loads(raw)["list"] if e.get("type") == "mod"}
        check("automodpack: раздача читается", True, f"{len(dist)} модов")
        for name, sha in android_expect.items():
            if name not in dist:
                check(f"automodpack: {name}", False, "нет в раздаче — Android не получит")
            elif dist[name] == sha:
                check(f"automodpack: {name}", True, "sha1 совпал")
            else:
                check(f"automodpack: {name}", False, "sha1 в раздаче отличается")
    except Exception as e:
        check("automodpack: раздача читается", False, str(e)[:100])

    failed = [r for r in results if not r[1]]
    print("\nИТОГ: " + ("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ" if not failed else f"ПРОВАЛЕНО: {len(failed)}"))
    return 0 if not failed else 1


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--log" in args:
        sys.exit(main_log(args[args.index("--log") + 1]))
    if "--server" in args:
        sys.exit(main_server())
    local = args[args.index("--local") + 1] if "--local" in args else None
    sys.exit(main_offline(local))
