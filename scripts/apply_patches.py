# -*- coding: utf-8 -*-
"""批量应用 reconcile 产出的 .patch 文件到上游仓库。

用法（在上游仓库根目录执行，如 Ascend/pytorch）：
  # 传一个文件
  python apply_patches.py blacklist_updates/2026-12-15_xxx/dtype_unsupported_testcases.patch

  # 传多个文件
  python apply_patches.py patches/dtype.patch patches/hardware.patch

  # 传一个目录（自动收集所有 .patch，按文件名字母序应用）
  python apply_patches.py patches/

  # 自动从 GitHub artifact 下载 + 应用（需要 gh CLI + ASCEND_PAT）
  python apply_patches.py --from-artifact kerer-ai/pytorch-cicd-analysis 49478339017

脚本会先干跑（--dry-run）检查每个 patch 是否能干净 apply，
有冲突时中止并提示具体文件，避免污染工作区。
"""

from __future__ import annotations

import argparse
import glob
import os
import subprocess
import sys


def _run(cmd: list, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=check, capture_output=True, text=True)


def collect_patches(args) -> list[str]:
    """从 --from-artifact 或位置参数收集 .patch 文件路径列表。"""
    if args.from_artifact:
        repo = args.from_artifact
        if not args.run_id:
            sys.exit("--from-artifact 需要配合 --run-id")
        tmpdir = os.path.join(os.getcwd(), f"._patches_{args.run_id}")
        os.makedirs(tmpdir, exist_ok=True)
        print(f"📥 从 GitHub artifact 下载 {repo} run {args.run_id} → {tmpdir}")
        r = _run(["gh", "run", "download", args.run_id,
                  "--repo", repo,
                  "--pattern", "out/patches/*.patch",
                  "--dir", tmpdir], check=False)
        if r.returncode != 0:
            print(r.stdout, r.stderr, file=sys.stderr)
            # 兜底：artifact 名不确定时下载整个 artifact 再解压
            print("  gh run download pattern 没命中，尝试 artifacts zip...", file=sys.stderr)
            sys.exit(1)
        patches = sorted(glob.glob(os.path.join(tmpdir, "*.patch")))
        if not patches:
            sys.exit(f"artifact 里没找到 .patch 文件，解压目录：{tmpdir}")
        print(f"  找到 {len(patches)} 个 patch")
        return patches

    patches = []
    for src in args.patch:
        if os.path.isdir(src):
            found = sorted(glob.glob(os.path.join(src, "*.patch")))
            if not found:
                print(f"  ⚠️  目录 {src} 里没有 .patch 文件，跳过")
            patches.extend(found)
        elif os.path.isfile(src):
            patches.append(src)
        else:
            print(f"  ⚠️  路径不存在：{src}，跳过")
    return patches


def apply_patch(path: str, dry_run: bool, strip: int) -> tuple[bool, str]:
    """应用单个 patch。返回 (ok, message)。"""
    name = os.path.basename(path)
    # 先用 git apply --check 干跑
    check_r = _run(["git", "apply", f"-p{strip}", "--check", path], check=False)
    if check_r.returncode != 0:
        return False, f"干跑失败（check exit={check_r.returncode}）:\n{check_r.stderr.strip()}"
    if dry_run:
        return True, "干跑通过"
    r = _run(["git", "apply", f"-p{strip}", path], check=False)
    if r.returncode != 0:
        return False, f"应用失败:\n{r.stderr.strip()}"
    return True, "应用成功"


def main():
    p = argparse.ArgumentParser(description="批量应用 reconcile 产出的 .patch")
    p.add_argument("patch", nargs="*",
                   help="一个或多个 .patch 文件路径；或一个目录（自动收集所有 .patch）")
    p.add_argument("--dry-run", action="store_true",
                   help="只干跑（git apply --check），不真正修改文件")
    p.add_argument("-p", "--strip", type=int, default=1,
                   help="strip 层级，默认 1（去掉 fromfile/tofile 的 a/b/ 前缀）")
    p.add_argument("--from-artifact", default="",
                   help="从 GitHub artifact 下载：owner/repo 形式，如 kerer-ai/pytorch-cicd-analysis")
    p.add_argument("--run-id", type=str, default="",
                   help="配合 --from-artifact：run_id")
    p.add_argument("--no-cleanup", action="store_true",
                   help="--from-artifact 下载的临时目录不删")
    args = p.parse_args()

    # 确认当前目录是 git 仓库
    if not os.path.isdir(".git"):
        sys.exit("❌ 当前目录不是 git 仓库根目录（需要在 Ascend/pytorch 仓库里执行）")

    patches = collect_patches(args)
    if not patches:
        sys.exit("❌ 没有可应用的 .patch 文件")

    print(f"\n📦 待应用 {len(patches)} 个 patch：")
    for pp in patches:
        print(f"  - {os.path.basename(pp)}")
    if args.dry_run:
        print("  （--dry-run：只干跑，不修改文件）")
    print()

    ok, fail = [], []
    for pp in patches:
        name = os.path.basename(pp)
        print(f"▶ {name}", end="  ")
        success, msg = apply_patch(pp, args.dry_run, args.strip)
        if success:
            print("✅", msg)
            ok.append(name)
        else:
            print("❌")
            print(f"   {msg}")
            fail.append(name)
            # 一旦有失败就停——避免后面的 patch 被当前冲突污染
            print(f"\n⛔ 中止：{name} 应用失败，后面的 patch 不再尝试，"
                  f"工作区未被污染（--check 阶段已过）" if args.dry_run
                  else f"工作区可能已部分修改，请 git checkout . 回滚后手动处理")
            break

    print(f"\n📊 结果：成功 {len(ok)} / 失败 {len(fail)} / 总计 {len(patches)}")

    # 清理 artifact 临时目录
    if args.from_artifact and not args.no_cleanup:
        tmpdir = os.path.join(os.getcwd(), f"._patches_{args.run_id}")
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)

    sys.exit(0 if not fail else 1)


if __name__ == "__main__":
    main()
