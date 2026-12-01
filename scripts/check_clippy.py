#!/usr/bin/env python3
"""在本地复现 .github/workflows/ci.yml 的 lint job（fmt + clippy + 可选 cargo-deny）。

脚本会先检查工具链，缺什么补什么：

  Rust nightly + aarch64-linux-android target -> rustup 安装
  Android NDK                                -> 分段并发下载后解压
  BoringSSL 源码与构建                        -> git clone + cmake 构建

任何下载步骤重试 RETRIES 次仍失败就直接退出，不会带着半成品继续编译。
"""

import argparse
import concurrent.futures
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_DIR = REPO_ROOT / ".ci"
BSSL_SRC = CI_DIR / "boringssl"
NDK_VERSION = "30.0.16248370"
NDK_URL = "https://dl.google.com/android/repository/android-ndk-r30-linux.zip"
NDK_HOST_TAG = "linux-x86_64"
API_LEVEL = 26
RETRIES = 3
DOWNLOAD_CONNECTIONS = 16


class StepError(RuntimeError):
    pass


def log(message: str) -> None:
    print(f"[check-clippy] {message}", flush=True)


def run(cmd: list[str], *, env: dict[str, str] | None = None, check: bool = True) -> int:
    log("$ " + " ".join(cmd))
    result = subprocess.run(cmd, cwd=REPO_ROOT, env=env)
    if check and result.returncode != 0:
        raise StepError(f"command failed ({result.returncode}): {' '.join(cmd)}")
    return result.returncode


def augment_path() -> None:
    """把用户级工具目录补进 PATH（ninja、bindgen、cargo 安装的二进制）。"""
    for directory in (Path.home() / ".cargo" / "bin", Path.home() / ".local" / "bin"):
        if directory.is_dir() and str(directory) not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] = f"{directory}{os.pathsep}{os.environ.get('PATH', '')}"


def require(command: str, hint: str) -> None:
    if shutil.which(command) is None:
        raise StepError(f"缺少 {command}：{hint}")


def ensure_tools() -> None:
    require("cargo", "请安装 Rust：https://rustup.rs")
    require("rustup", "请安装 rustup")
    require("git", "请安装 git")
    require("cmake", "请安装 cmake：sudo apt-get install -y cmake")
    require("unzip", "请安装 unzip：sudo apt-get install -y unzip")
    require("protoc", "请安装 protobuf-compiler：sudo apt-get install -y protobuf-compiler")
    require("curl", "请安装 curl")
    if shutil.which("go") is None:
        raise StepError("BoringSSL 构建需要 Go：sudo apt-get install -y golang-go")
    require("ninja", "engineer bridge 需要 ninja：python3 -m pip install --user ninja")


def ensure_rust() -> None:
    toolchains = subprocess.run(
        ["rustup", "toolchain", "list"], capture_output=True, text=True, check=False
    ).stdout
    if "nightly" not in toolchains:
        log("安装 nightly 工具链")
        run(["rustup", "toolchain", "install", "nightly"])
    else:
        run(["rustup", "component", "add", "rustfmt", "clippy", "--toolchain", "nightly"])

    targets = subprocess.run(
        ["rustup", "target", "list", "--installed", "--toolchain", "nightly"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    if "aarch64-linux-android" not in targets:
        log("安装 aarch64-linux-android target")
        run(["rustup", "target", "add", "aarch64-linux-android", "--toolchain", "nightly"])


def ensure_build_tools(sdk_root: Path) -> None:
    """pif-spoof 的 build.rs 写死了 build-tools/35.0.0，缺了就借用已装的新版本。"""
    wanted = sdk_root / "build-tools" / "35.0.0"
    if wanted.is_dir():
        return
    versions = sorted(path for path in (sdk_root / "build-tools").glob("*") if path.is_dir())
    if not versions:
        raise StepError("Android SDK 里没有 build-tools，请安装 build-tools;35.0.0")
    wanted.parent.mkdir(parents=True, exist_ok=True)
    wanted.symlink_to(versions[-1].name, target_is_directory=True)
    log(f"build-tools/35.0.0 缺失，已链接到 {versions[-1].name}")


def ensure_bindgen() -> None:
    if shutil.which("bindgen"):
        return
    # 复用本机已有的 bindgen（例如内核工具链里自带的），避免联网安装。
    for pattern in ("kernel_workspace/*/bin/bindgen", ".local/bin/bindgen"):
        for candidate in sorted(Path.home().glob(pattern)):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                link = Path.home() / ".cargo" / "bin" / "bindgen"
                link.parent.mkdir(parents=True, exist_ok=True)
                if link.exists() or link.is_symlink():
                    link.unlink()
                link.symlink_to(candidate)
                log(f"复用已有 bindgen：{candidate}")
                if shutil.which("bindgen"):
                    return
    log("安装 bindgen-cli（BoringSSL 生成 Rust 绑定需要）")
    for attempt in range(1, RETRIES + 1):
        if run(["cargo", "install", "bindgen-cli", "--locked"], check=False) == 0:
            return
        log(f"第 {attempt}/{RETRIES} 次安装 bindgen-cli 失败")
    raise StepError("找不到 bindgen，也无法安装 bindgen-cli，已停止")


def ndk_candidates(explicit: str | None) -> list[Path]:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    for name in ("ANDROID_NDK_ROOT", "ANDROID_NDK_HOME", "NDK_PATH"):
        value = os.environ.get(name)
        if value:
            candidates.append(Path(value).expanduser())
    # 本机已有的独立 NDK 目录（~/.bashrc 里导出的那个）
    candidates.append(Path.home() / "ndk_temp")
    for sdk in filter(None, (os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"))):
        candidates.append(Path(sdk).expanduser() / "ndk" / NDK_VERSION)
        candidates.append(Path(sdk).expanduser() / "ndk-bundle")
    sdk_default = Path.home() / "Android" / "Sdk"
    candidates.append(sdk_default / "ndk" / NDK_VERSION)
    candidates.append(sdk_default / "ndk-bundle")
    return candidates


def is_ndk(path: Path) -> bool:
    return (path / "toolchains" / "llvm" / "prebuilt" / NDK_HOST_TAG).is_dir()


def find_ndk(explicit: str | None) -> Path | None:
    for candidate in ndk_candidates(explicit):
        if candidate.is_dir() and is_ndk(candidate):
            return candidate.resolve()
    return None


def download_part(url: str, start: int, end: int, target: Path) -> None:
    for attempt in range(1, RETRIES + 1):
        result = subprocess.run(
            [
                "curl",
                "-sSL",
                "--fail",
                "--retry",
                "2",
                "--connect-timeout",
                "20",
                "-r",
                f"{start}-{end}",
                "-o",
                str(target),
                url,
            ],
            check=False,
        )
        if result.returncode == 0 and target.stat().st_size == end - start + 1:
            return
        log(f"分片 {start}-{end} 第 {attempt} 次下载失败，重试")
    raise StepError(f"下载失败：{url} 分片 {start}-{end}")


def download_ndk(destination: Path) -> Path:
    CI_DIR.mkdir(parents=True, exist_ok=True)
    archive = CI_DIR / "android-ndk.zip"
    log(f"下载 NDK {NDK_VERSION}（{DOWNLOAD_CONNECTIONS} 路并发分段）")
    head = subprocess.run(
        ["curl", "-sSIL", "--connect-timeout", "20", NDK_URL], capture_output=True, text=True
    ).stdout
    size = 0
    for line in head.splitlines():
        if line.lower().startswith("content-length:"):
            size = int(line.split(":", 1)[1].strip())
    if size <= 0:
        raise StepError(f"无法获取 NDK 大小：{NDK_URL}")

    chunk = max(size // DOWNLOAD_CONNECTIONS, 1 << 20)
    ranges = [(start, min(start + chunk - 1, size - 1)) for start in range(0, size, chunk)]
    parts_dir = CI_DIR / "ndk-parts"
    if parts_dir.exists():
        shutil.rmtree(parts_dir)
    parts_dir.mkdir(parents=True)

    try:
        with concurrent.futures.ThreadPoolExecutor(DOWNLOAD_CONNECTIONS) as pool:
            futures = [
                pool.submit(download_part, NDK_URL, start, end, parts_dir / f"{index:04d}")
                for index, (start, end) in enumerate(ranges)
            ]
            for future in concurrent.futures.as_completed(futures):
                future.result()
    except StepError:
        shutil.rmtree(parts_dir, ignore_errors=True)
        raise StepError("NDK 下载失败（网络不可用），已停止")

    with archive.open("wb") as output:
        for index in range(len(ranges)):
            with (parts_dir / f"{index:04d}").open("rb") as part:
                shutil.copyfileobj(part, output)
    shutil.rmtree(parts_dir, ignore_errors=True)
    if archive.stat().st_size != size:
        raise StepError("NDK 压缩包大小不符，已停止")

    extract_dir = CI_DIR / "ndk-extract"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True)
    log("解压 NDK")
    run(["unzip", "-q", str(archive), "-d", str(extract_dir)])
    roots = [path for path in extract_dir.iterdir() if path.is_dir() and is_ndk(path)]
    if not roots:
        raise StepError("NDK 解压结果中找不到 toolchains/llvm/prebuilt")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        shutil.rmtree(destination)
    shutil.move(str(roots[0]), destination)
    shutil.rmtree(extract_dir, ignore_errors=True)
    archive.unlink(missing_ok=True)
    repair_symlinks(destination)
    return destination


def repair_symlinks(root: Path) -> None:
    """用 zipfile 解压时符号链接会变成小文本文件，这里按内容还原。"""
    repaired = 0
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if path.stat().st_size > 512:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if not data or b"\x00" in data or b"\n" in data or b" " in data:
            continue
        target = data.decode("utf-8", "ignore")
        candidate = path.parent / target
        if target and candidate != path and candidate.exists():
            path.unlink()
            path.symlink_to(target)
            repaired += 1
    if repaired:
        log(f"修复 {repaired} 个符号链接")


def fix_ndk_permissions(ndk_root: Path) -> None:
    """zip 解压不保留可执行位，clang/llvm-ar 需要手动补上。"""
    bin_dir = ndk_root / "toolchains" / "llvm" / "prebuilt" / NDK_HOST_TAG / "bin"
    if not bin_dir.is_dir():
        return
    for path in bin_dir.iterdir():
        if path.is_file() and not path.stat().st_mode & 0o100:
            path.chmod(path.stat().st_mode | 0o755)


def ensure_ndk(explicit: str | None) -> Path:
    found = find_ndk(explicit)
    if found:
        log(f"使用已有 NDK：{found}")
        repair_symlinks(found)
        fix_ndk_permissions(found)
        return found
    for attempt in range(1, RETRIES + 1):
        try:
            destination = Path.home() / "Android" / "Sdk" / "ndk" / NDK_VERSION
            ndk_root = download_ndk(destination)
            fix_ndk_permissions(ndk_root)
            return ndk_root
        except StepError as error:
            log(f"第 {attempt}/{RETRIES} 次获取 NDK 失败：{error}")
    raise StepError("NDK 多次下载失败（网络问题），已停止")


def ensure_boringssl(ndk_root: Path) -> Path:
    rust_dir = BSSL_SRC / "rust" / "bssl-sys"
    if not rust_dir.is_dir():
        CI_DIR.mkdir(parents=True, exist_ok=True)
        for attempt in range(1, RETRIES + 1):
            if BSSL_SRC.exists():
                shutil.rmtree(BSSL_SRC)
            result = subprocess.run(
                [
                    "git",
                    "clone",
                    "--depth",
                    "1",
                    "https://boringssl.googlesource.com/boringssl",
                    str(BSSL_SRC),
                ],
                cwd=REPO_ROOT,
                check=False,
            )
            if result.returncode == 0 and rust_dir.is_dir():
                break
            log(f"第 {attempt}/{RETRIES} 次克隆 BoringSSL 失败")
        else:
            raise StepError("BoringSSL 源码多次克隆失败（网络问题），已停止")

    build_dir = BSSL_SRC / "build"
    if not (build_dir / "libcrypto.a").is_file():
        sysroot = ndk_root / "toolchains" / "llvm" / "prebuilt" / NDK_HOST_TAG / "sysroot"
        toolchain = ndk_root / "build" / "cmake" / "android.toolchain.cmake"
        run(
            [
                "cmake",
                "-S",
                str(BSSL_SRC),
                "-B",
                str(build_dir),
                "-DRUST_BINDINGS=aarch64-linux-android",
                f"-DCMAKE_SYSROOT={sysroot}",
                f"-DCMAKE_TOOLCHAIN_FILE={toolchain}",
                "-DCMAKE_C_FLAGS=-mno-outline-atomics",
                "-DCMAKE_CXX_FLAGS=-mno-outline-atomics",
                "-DANDROID_ABI=arm64-v8a",
                f"-DANDROID_PLATFORM=android-{API_LEVEL}",
            ]
        )
        run(["cmake", "--build", str(build_dir), "--parallel", str(os.cpu_count() or 4)])
    return build_dir


def write_cargo_config(ndk_root: Path) -> None:
    run(
        [
            sys.executable,
            "scripts/setup_cargo_config.py",
            "--force",
            "--ndk-root",
            str(ndk_root),
            "--api-level",
            str(API_LEVEL),
            "--host-tag",
            NDK_HOST_TAG,
        ]
    )
    config = REPO_ROOT / ".cargo" / "config.toml"
    with config.open("a", encoding="utf-8") as handle:
        handle.write(
            "\n[patch.crates-io]\n"
            f'bssl-sys = {{ path = "{BSSL_SRC / "rust" / "bssl-sys"}" }}\n'
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="本地执行 CI 的 fmt/clippy 质量检查。")
    parser.add_argument("--ndk-root", help="已有 NDK 路径，默认自动探测")
    parser.add_argument("--skip-deny", action="store_true", help="跳过 cargo-deny")
    args = parser.parse_args()

    augment_path()

    try:
        ensure_tools()
        ensure_rust()
        ensure_bindgen()
        ndk_root = ensure_ndk(args.ndk_root)
        build_dir = ensure_boringssl(ndk_root)
        write_cargo_config(ndk_root)
    except StepError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    env = os.environ.copy()
    env["BORINGSSL_BUILD_DIR"] = str(build_dir)
    env["CARGO_HUSKY_DONT_INSTALL_HOOKS"] = "1"
    env.pop("RUSTFLAGS", None)
    # pif-spoof 的 build.rs 需要 SDK/JDK 才能生成 engineer bridge 的 dex。
    sdk_root = env.get("ANDROID_HOME") or env.get("ANDROID_SDK_ROOT")
    if not sdk_root:
        default_sdk = Path.home() / "Android" / "Sdk"
        sdk_root = str(default_sdk if default_sdk.is_dir() else ndk_root.parent.parent)
    env["ANDROID_HOME"] = sdk_root
    env["ANDROID_SDK_ROOT"] = sdk_root
    try:
        ensure_build_tools(Path(sdk_root))
    except StepError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    env["ANDROID_NDK_ROOT"] = env.get("ANDROID_NDK_ROOT") or str(ndk_root)
    if not env.get("JAVA_HOME"):
        # 必须是带 javac 的 JDK，纯 JRE 目录（如 default-java）会构建失败。
        for javac in sorted(Path("/usr/lib/jvm").glob("*/bin/javac")):
            env["JAVA_HOME"] = str(javac.parent.parent)
            break

    steps = [
        ["cargo", "+nightly", "fmt", "--all", "--", "--check"],
        [
            "cargo",
            "+nightly",
            "clippy",
            "--target",
            "aarch64-linux-android",
            "--workspace",
            "--all-targets",
            "--",
            "-D",
            "warnings",
        ],
    ]
    if not args.skip_deny and shutil.which("cargo-deny"):
        steps.append(["cargo", "+nightly", "deny", "--workspace", "check"])

    for step in steps:
        if run(step, env=env, check=False) != 0:
            print(f"error: {' '.join(step[:3])} 未通过", file=sys.stderr)
            return 1
    log("全部检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
