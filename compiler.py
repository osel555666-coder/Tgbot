"""Сборка JNI (.so через ndk-build) и Pawn (.amx через pawncc) в изоляции.

Изоляция:
  • отдельная временная папка на каждую сборку, удаляется после;
  • безопасная распаковка zip (без выхода за папку, лимиты по размеру/числу файлов);
  • subprocess без shell, с чистым окружением (токен бота туда не попадает);
  • rlimit по CPU / размеру файла / числу дескрипторов + общий таймаут;
  • если бот запущен от root — каждая сборка идёт под отдельным непривилегированным uid.
"""
from __future__ import annotations

import asyncio
import itertools
import os
import re
import resource
import shutil
import signal
import zipfile
from dataclasses import dataclass
from pathlib import Path

import config


@dataclass
class BuildResult:
    ok: bool
    log: str = ""
    path: Path | None = None
    filename: str | None = None


class BuildError(Exception):
    pass


class BuildTimeout(Exception):
    pass


_uid_counter = itertools.count()


# ── утилиты ─────────────────────────────────────────────────────────────────
def _safe_stem(name: str) -> str:
    stem = Path(name).stem or "output"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", stem)[:60] or "output"


def safe_extract(zip_path: Path, dest: Path) -> None:
    dest = dest.resolve()
    total = 0
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > config.MAX_ARCHIVE_FILES:
            raise BuildError("В архиве слишком много файлов.")
        for info in infos:
            # симлинки пропускаем
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                continue
            target = (dest / info.filename).resolve()
            if target != dest and not str(target).startswith(str(dest) + os.sep):
                raise BuildError("Недопустимый путь внутри архива.")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                while chunk := src.read(65536):
                    total += len(chunk)
                    if total > config.MAX_UNPACKED_BYTES:
                        raise BuildError("Архив слишком большой после распаковки.")
                    out.write(chunk)


def _chown_tree(path: Path, uid: int) -> None:
    os.chown(path, uid, uid)
    for root, dirs, files in os.walk(path):
        for n in dirs + files:
            try:
                os.chown(os.path.join(root, n), uid, uid, follow_symlinks=False)
            except FileNotFoundError:
                pass


def _tail(path: Path, n: int = 3000) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def _env(workdir: Path) -> dict[str, str]:
    return {
        "PATH": f"/usr/local/bin:/usr/bin:/bin:{config.NDK_HOME}",
        "HOME": str(workdir),
        "TMPDIR": str(workdir),
        "LANG": "C.UTF-8",
        "ANDROID_NDK_HOME": config.NDK_HOME,
        "LD_LIBRARY_PATH": "/usr/local/lib:/usr/lib/i386-linux-gnu",
    }


def _make_preexec(uid: int | None):
    def _limits() -> None:
        resource.setrlimit(resource.RLIMIT_CPU, (config.BUILD_CPU_SECONDS, config.BUILD_CPU_SECONDS))
        resource.setrlimit(resource.RLIMIT_FSIZE, (config.MAX_FILE_BYTES, config.MAX_FILE_BYTES))
        resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
        if uid is not None:
            os.setgroups([])
            os.setgid(uid)
            os.setuid(uid)
    return _limits


async def _run(args: list[str], cwd: Path, workdir: Path, logfile: Path, uid: int | None) -> int:
    with open(logfile, "wb") as lf:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(cwd),
            env=_env(workdir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=lf,
            stderr=asyncio.subprocess.STDOUT,
            preexec_fn=_make_preexec(uid),
            start_new_session=True,
        )
        try:
            await asyncio.wait_for(proc.wait(), config.BUILD_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
            raise BuildTimeout
        return proc.returncode


def _prepare_sandbox(workdir: Path) -> int | None:
    """Если бот запущен от root — отдаём папку сборки отдельному uid."""
    if os.getuid() != 0:
        return None
    uid = config.JOB_UID_BASE + next(_uid_counter) % 5000
    _chown_tree(workdir, uid)
    os.chmod(workdir, 0o700)
    return uid


def _finish_file(path: Path, filename: str, log: str) -> BuildResult:
    if path.stat().st_size > config.MAX_RESULT_BYTES:
        return BuildResult(False, "Результат больше 49 МБ — Telegram не позволит его отправить.")
    return BuildResult(True, log, path, filename)


# ── JNI ─────────────────────────────────────────────────────────────────────
async def build_jni(archive: Path, workdir: Path) -> BuildResult:
    src = workdir / "src"
    src.mkdir()
    try:
        safe_extract(archive, src)
    except BuildError as e:
        return BuildResult(False, str(e))
    except (zipfile.BadZipFile, RuntimeError):
        return BuildResult(False, "Не удалось прочитать архив. Нужен обычный (не зашифрованный) .zip.")

    mks = sorted(src.rglob("Android.mk"), key=lambda p: len(p.parts))
    if not mks:
        return BuildResult(False, "Не найден Android.mk. В архиве должна быть папка jni с Android.mk.")
    mk = mks[0]
    jni_dir = mk.parent
    root = jni_dir.parent
    app_mk = jni_dir / "Application.mk"
    if not app_mk.exists():
        app_mk.write_text("APP_ABI := armeabi-v7a arm64-v8a\nAPP_PLATFORM := android-21\n")

    uid = _prepare_sandbox(workdir)
    logfile = workdir / "build.log"
    args = [
        f"{config.NDK_HOME}/ndk-build",
        f"NDK_PROJECT_PATH={root}",
        f"APP_BUILD_SCRIPT={mk}",
        f"NDK_APPLICATION_MK={app_mk}",
        f"NDK_OUT={root}/obj",
        f"NDK_LIBS_OUT={root}/libs",
        "-j2",
    ]
    try:
        rc = await _run(args, root, workdir, logfile, uid)
    except BuildTimeout:
        return BuildResult(False, f"Сборка превысила лимит времени ({config.BUILD_TIMEOUT} с).")
    except FileNotFoundError:
        return BuildResult(False, "ndk-build не найден на сервере (Android NDK не установлен).")

    log = _tail(logfile)
    libs = sorted((root / "libs").rglob("*.so")) if (root / "libs").exists() else []
    if rc != 0 or not libs:
        return BuildResult(False, log or "ndk-build завершился с ошибкой без вывода.")

    if len(libs) == 1:
        return _finish_file(libs[0], libs[0].name, log)
    archive_out = shutil.make_archive(str(workdir / "libs_out"), "zip", root / "libs")
    return _finish_file(Path(archive_out), "libs.zip", log)


# ── Pawn ────────────────────────────────────────────────────────────────────
def _pick_main(src: Path) -> Path | None:
    cands = [p for p in src.rglob("*.pwn") if p.is_file()]
    if not cands:
        return None

    def has_main(p: Path) -> bool:
        try:
            if p.stat().st_size > 5 * 1024 * 1024:
                return False
            return re.search(r"\bmain\s*\(", p.read_text(errors="ignore")) is not None
        except OSError:
            return False

    pool = [p for p in cands if has_main(p)] or cands
    pool = [p for p in pool if "gamemodes" in p.parts] or pool
    return max(pool, key=lambda p: p.stat().st_size)


async def build_pawn(archive: Path, workdir: Path, original_name: str) -> BuildResult:
    src = workdir / "src"
    src.mkdir()
    stem = _safe_stem(original_name)

    if original_name.lower().endswith(".pwn"):
        main = src / f"{stem}.pwn"
        shutil.copyfile(archive, main)
    else:
        try:
            safe_extract(archive, src)
        except BuildError as e:
            return BuildResult(False, str(e))
        except (zipfile.BadZipFile, RuntimeError):
            return BuildResult(False, "Не удалось прочитать архив. Нужен обычный (не зашифрованный) .zip.")
        main = _pick_main(src)
        if main is None:
            return BuildResult(False, "В архиве не найден ни один .pwn файл.")
        stem = _safe_stem(main.name)

    out = main.with_suffix(".amx")

    include_dirs: list[Path] = [main.parent, src, src / "pawno" / "include",
                                src / "qawno" / "include", src / "include"]
    include_dirs += sorted({p.parent for p in src.rglob("*.inc")})[:50]   # includes из самого мода
    include_dirs += config.PAWN_INCLUDE_DIRS                               # стандартные (a_samp и т.п.)
    seen, includes = set(), []
    for d in include_dirs:
        d = d.resolve()
        if d.exists() and d not in seen:
            seen.add(d)
            includes.append(f"-i{d}")

    uid = _prepare_sandbox(workdir)
    logfile = workdir / "build.log"
    args = [config.PAWNCC, str(main), f"-o{out}", "-;+", "-(+", "-d3", *includes]
    try:
        rc = await _run(args, main.parent, workdir, logfile, uid)
    except BuildTimeout:
        return BuildResult(False, f"Компиляция превысила лимит времени ({config.BUILD_TIMEOUT} с).")
    except FileNotFoundError:
        return BuildResult(False, "pawncc не найден на сервере (компилятор Pawn не установлен).")

    log = _tail(logfile)
    if rc != 0 or not out.exists():
        return BuildResult(False, log or "pawncc завершился с ошибкой без вывода.")
    return _finish_file(out, f"{stem}.amx", log)
