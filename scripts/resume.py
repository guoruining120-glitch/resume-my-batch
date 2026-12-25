"""Plan a local batch and record explicit acceptance of individual outputs."""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile


STATE = ".batch-receipts"
READY, HOLD, BLOCK, SKIP = "待生成", "需复核", "受阻", "可跳过"


class Invalid(Exception):
    pass


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Invalid("JSON 有重名字段")
    return obj


class Number:
    """Keep a JSON number's spelling, including its precision and exponent."""

    def __init__(self, raw):
        self.raw = raw


def invalid_number(_):
    raise Invalid("参数不能使用 NaN 或 Infinity")


def encode(obj):
    """Sort object keys while keeping numeric literals distinct from strings."""
    if isinstance(obj, Number):
        return obj.raw.encode("ascii")
    if isinstance(obj, dict):
        fields = (encode(k) + b":" + encode(obj[k]) for k in sorted(obj))
        return b"{" + b",".join(fields) + b"}"
    if isinstance(obj, list):
        return b"[" + b",".join(map(encode, obj)) + b"]"
    return json.dumps(obj, allow_nan=False).encode()


def key(path):
    """Validate portable, relative paths before touching the disk."""
    if not isinstance(path, str) or any(ch in path for ch in "\\:"):
        raise Invalid("路径须用正斜线分隔")
    for part in path.split("/"):
        if (not part or not part.isprintable() or part.endswith((" ", "."))
                or part.casefold() == STATE or part != part.strip()):
            raise Invalid("路径不能越界、包含空段或指向收据目录")
    return path.casefold()


def check_type(info, directory):
    test = stat.S_ISDIR if directory else stat.S_ISREG
    if not test(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise Invalid("发现链接、重解析点或文件类型不符")
    if not directory and info.st_nlink > 1:
        raise Invalid("请使用无硬链接的独立文件")


def load(manifest):
    check_type(manifest.lstat(), False)
    raw = json.loads(manifest.read_text(encoding="utf-8-sig"), object_pairs_hook=unique,
                     parse_int=Number, parse_float=Number, parse_constant=invalid_number)
    if (not isinstance(raw, dict) or set(raw) != {"jobs"}
            or not isinstance(raw["jobs"], list) or not raw["jobs"]):
        raise Invalid("需要非空的 jobs 数组")
    jobs, outputs, sources = {}, set(), {key(manifest.name)}
    for row in raw["jobs"]:
        if not isinstance(row, dict) or set(row) != {"id", "inputs", "params", "output"}:
            raise Invalid("每项只填 id、inputs、params、output")
        tag = row["id"]
        if not isinstance(tag, str) or not re.fullmatch("[A-Za-z0-9_-]{1,32}", tag):
            raise Invalid("任务代号须为 1 至 32 个英文字母、数字、连字符或下划线")
        if tag in jobs or not isinstance(row["inputs"], list) or not row["inputs"]:
            raise Invalid("请检查重复代号和依赖文件列表")
        if not isinstance(row["params"], dict):
            raise Invalid("params 须为 JSON 对象")
        sources.update(key(f) for f in row["inputs"])
        dest = key(row["output"])
        if dest in outputs:
            raise Invalid("多个任务不能共用输出路径")
        outputs.add(dest)
        jobs[tag] = row
    if sources & outputs:
        raise Invalid("输出不能与清单或任一输入重叠。多阶段任务请分清单")
    return jobs


def digest(root, relative, optional=False):
    """Only the final file may be absent. Verify it stayed still throughout."""
    parts = relative.split("/")
    path = root
    for part in parts[:-1]:
        path /= part
        check_type(path.lstat(), True)
    path /= parts[-1]
    try:
        initial = path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise
    check_type(initial, False)
    if not initial.st_size:
        raise Invalid("文件为空")
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        while data := stream.read(1024 * 1024):
            checksum.update(data)
        final = os.fstat(stream.fileno())
        if stream.tell() != initial.st_size:
            raise Invalid("读取时文件长度改变")
    for now in (final, path.lstat()):
        if any(getattr(initial, f) != getattr(now, f)
               for f in ("st_dev", "st_ino", "st_size", "st_mtime_ns")):
            raise Invalid("读取时文件发生变化")
    return checksum.hexdigest()


def ticket(root, job):
    hashes = [digest(root, f) for f in job["inputs"]]
    return hashlib.sha256(encode([1, job, hashes])).hexdigest()


def receipt(root, task, product):
    payload = encode({"version": 1, "ticket": task, "output": product}) + b"\n"
    path = root / STATE / (hashlib.sha256(payload).hexdigest() + ".json")
    return path, payload


def recorded(path, payload):
    try:
        check_type(path.parent.lstat(), True)
        check_type(path.lstat(), False)
    except FileNotFoundError:
        return False
    with path.open("rb") as stream:
        if stream.read(len(payload) + 1) != payload:
            raise Invalid("对应收据损坏，请保留现场并核实")
    return True


def inspect(root, job):
    try:
        task = ticket(root, job)
        product = digest(root, job["output"], optional=True)
        if product is None:
            return READY, task
        if recorded(*receipt(root, task, product)):
            return SKIP, "与验收记录一致"
        return HOLD, "已有文件，但无匹配收据。保留文件并检查版本"
    except Invalid as error:
        return BLOCK, str(error)
    except OSError:
        return BLOCK, "缺少依赖、输出父目录不存在或读取失败"


def plan(root, jobs):
    tally = Counter()
    for tag, job in jobs.items():
        state, note = inspect(root, job)
        tally[state] += 1
        print(f"{tag}  {state}  {note}")
    print(" ｜ ".join(f"{k} {tally[k]}" for k in (READY, HOLD, BLOCK, SKIP)))
    return int(tally[SKIP] != len(jobs))


def accept(root, job, previous):
    before = ticket(root, job)
    if previous != before:
        raise Invalid("任务指纹不一致，请重新规划")
    product = digest(root, job["output"])
    if ticket(root, job) != before:
        raise Invalid("验收时依赖发生变化")
    path, payload = receipt(root, before, product)
    if not recorded(path, payload):
        path.parent.mkdir(exist_ok=True)
        check_type(path.parent.lstat(), True)
        with path.open("xb") as stream:
            stream.write(payload)
    if inspect(root, job)[0] != SKIP:
        raise Invalid("登记后复查未通过，请重新规划")


def demo():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        rows = [{"id": tag, "inputs": [tag + ".txt"],
                 "params": {"width": 80}, "output": tag + ".out"} for tag in "ABCD"]
        manifest = root / "jobs.json"
        manifest.write_bytes(encode({"jobs": rows}))
        jobs = load(manifest)
        for tag, job in jobs.items():
            (root / job["inputs"][0]).write_bytes(b"draft")
            state, code = inspect(root, job)
            if state != READY:
                raise Invalid("演示数据创建失败")
            if tag != "D":
                (root / job["output"]).write_bytes(b"ready")
                accept(root, job, code)
        print("案例一  四页排版完成三页后中断")
        plan(root, jobs)
        print("\n案例二  A 换稿、B 改宽度、C 成品被同大小文件替换")
        (root / "A.txt").write_bytes(b"newer")
        rows[1]["params"]["width"] = 100
        manifest.write_bytes(encode({"jobs": rows}))
        (root / "C.out").write_bytes(b"other")
        plan(root, load(manifest))


def main(argv=None):
    parser = argparse.ArgumentParser(description="规划批次或记录单项验收", allow_abbrev=False)
    parser.add_argument("--demo", action="store_true", help="在临时目录演示两种中断情形")
    subs = parser.add_subparsers(dest="action")
    subs.add_parser("plan", allow_abbrev=False).add_argument("manifest", type=Path)
    done = subs.add_parser("accept", allow_abbrev=False)
    done.add_argument("manifest", type=Path)
    done.add_argument("tag")
    done.add_argument("ticket", help="生成前 plan 输出的 64 位指纹")
    done.add_argument("--checked", action="store_true", required=True,
                      help="确认已实际验收本次产物")
    args = parser.parse_args(argv)
    try:
        if args.demo and not args.action:
            demo()
            return 0
        if not args.action or args.demo:
            parser.error("请选择 --demo、plan 或 accept 其中一项")
        jobs = load(args.manifest)
        root = args.manifest.parent.resolve(strict=True)
        if args.action == "plan":
            return plan(root, jobs)
        if args.tag not in jobs:
            raise Invalid("清单没有这个任务")
        accept(root, jobs[args.tag], args.ticket)
        print(f"{args.tag}  已登记并回读核实")
        return 0
    except Invalid as error:
        parser.error(str(error))
    except (OSError, ValueError, RuntimeError):
        parser.error("请检查 UTF-8 JSON、文件完整性、目录和读写权限")


if __name__ == "__main__":
    sys.exit(main())
