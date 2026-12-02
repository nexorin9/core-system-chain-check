#!/usr/bin/env python3
"""登记公开数据集来源与许可证，并把结果写进 ``docs/data-provenance.md``。

院内真实数据本轮拿不到（HIS 库表与整改单系统未开放凭据），因此先按数据
获取纪律做一次**公开数据集检索**：逐个探测候选公开数据集的可达性与元数据，
把来源、许可证、字段贴合度登记下来。

**断网不阻断**：任何候选探测失败都只降级为「不可达 + 原因」，脚本照旧产出
``docs/data-provenance.md`` 并以退出码 0 结束——现场内网装不上这个脚本时，
文档仍然要有一份。

用法：

.. code-block:: bash

    python scripts/fetch_public_dataset.py                     # 联网探测
    python scripts/fetch_public_dataset.py --offline           # 跳过联网（内网/离线机）
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

#: 默认文档输出路径（相对项目根）。
DEFAULT_DOC = Path("docs/data-provenance.md")

#: 默认的合成数据集目录（相对项目根）。
DEFAULT_SYNTH_DIR = Path("tests/stress/synth")


@dataclass
class Candidate:
    """一个候选公开数据集。"""

    name: str
    url: str
    license: str
    field_fit: str
    usage: str


#: 候选公开数据集。按「与本产品的字段贴合度」排序。
CANDIDATES: Tuple[Candidate, ...] = (
    Candidate(
        name="Synthea 合成患者数据",
        url="https://raw.githubusercontent.com/synthetichealth/synthea/master/README.md",
        license="Apache-2.0（见仓库 LICENSE）；其合成数据按官方发布页声明的合成数据许可发布",
        field_fit=(
            "患者人口学、就诊、过敏、用药、检验与生命体征齐全，"
            "但没有中国医院的文书类型、医嘱类别与核心制度环节字段"
        ),
        usage="作为「合成住院病历应当长什么样」的参照与字段对齐清单，不直接入判定",
    ),
    Candidate(
        name="Synthea 官方样例数据包",
        url="https://s3.amazonaws.com/synthea-sample-data/synthea_sample_data.zip",
        license="Apache-2.0（同上）",
        field_fit="CSV 形态的完整样例，含患者、就诊、观察、用药等表；文件较大，只探测可达性不下载",
        usage="验证「批量真实形态 CSV 读取」这条路径，本轮不下载",
    ),
    Candidate(
        name="PhysioNet MIMIC-IV 演示子集",
        url="https://physionet.org/files/mimic-iv-demo/2.2/",
        license="PhysioNet 开放数据许可（演示子集免凭据访问）",
        field_fit=(
            "急诊住院的检验、用药、诊断与生命体征齐全，"
            "但字段是英文 ICD/NDC 口径，与国卫医发〔2018〕8 号的十八项制度节点无对应关系"
        ),
        usage="作为「危急值与抢救时限」类条款的量级参照，不进本轮判定",
    ),
    Candidate(
        name="国家卫生健康统计年鉴（口径参照）",
        url="https://www.nhc.gov.cn/",
        license="公开统计资料，可引用不可再分发",
        field_fit="只有年度汇总口径，没有记录级字段，无法支撑单次住院的时序判定",
        usage="仅用于核对报告里的数量级口径，不作为判定数据源",
    ),
)


def probe(candidate: Candidate, timeout: float) -> Dict[str, str]:
    """探测一个候选数据集的可达性。

    Args:
        candidate: 候选数据集。
        timeout: 单次请求超时秒数。

    Returns:
        含 ``status`` / ``detail`` / ``checked_at`` 的字典。
    """
    checked_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        import httpx
    except ImportError:  # pragma: no cover - 依赖缺失时的兜底
        return {
            "status": "未探测",
            "detail": "httpx 未安装，无法发起请求（不影响本地合成数据集）",
            "checked_at": checked_at,
        }

    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "csqc-provenance/1.0"},
        ) as client:
            response = client.get(candidate.url)
        code = response.status_code
        if 200 <= code < 300:
            status = "可访问"
        elif code in (401, 403, 412, 429):
            status = "受限"
        else:
            status = "不可用"
        return {
            "status": status,
            "detail": f"HTTP {code}，{len(response.content)} 字节",
            "checked_at": checked_at,
        }
    except Exception as error:  # noqa: BLE001 - 任何网络异常都只降级不阻断
        return {
            "status": "不可达",
            "detail": f"{type(error).__name__}：{error}",
            "checked_at": checked_at,
        }


def _synth_summary(synth_dir: Path) -> Dict[str, object]:
    """读合成数据集的规模摘要（目录不存在时给提示）。"""
    summary: Dict[str, object] = {"exists": synth_dir.exists(), "dir": str(synth_dir)}
    if not synth_dir.exists():
        return summary
    manifest = synth_dir / "MANIFEST.sha256"
    if manifest.exists():
        lines = [line for line in manifest.read_text(encoding="utf-8").splitlines() if line]
        summary["files"] = len(lines)
        summary["manifest"] = str(manifest)
    for name, key in (
        ("visits.csv", "visits"),
        ("doc_events.csv", "docs"),
        ("orders.csv", "orders"),
        ("critical_results.csv", "criticals"),
        ("labels.csv", "labels"),
        ("context_gaps.csv", "gaps"),
    ):
        path = synth_dir / name
        if path.exists():
            with path.open("r", encoding="utf-8") as handle:
                summary[key] = max(0, sum(1 for _ in handle) - 1)
    return summary


def render_doc(
    results: List[Tuple[Candidate, Dict[str, str]]],
    synth_dir: Path,
    offline: bool,
) -> str:
    """渲染 ``docs/data-provenance.md`` 正文。"""
    summary = _synth_summary(synth_dir)
    reachable = sum(1 for _candidate, info in results if info["status"] == "可访问")

    lines: List[str] = []
    lines.append("# 数据来源与许可证登记（data provenance）")
    lines.append("")
    lines.append(
        "本文件登记本产品验证数据的两条来源：**公开数据集**（下第二节）与"
        "**本地合成数据集**（下第一节）。院内真实住院数据本轮不可得，"
        "原因写在第一节末尾，不做「已经拿到真实数据」的表述。"
    )
    lines.append("")
    lines.append("## 一、本地合成数据集（本轮实际使用）")
    lines.append("")
    lines.append("| 项目 | 说明 |")
    lines.append("|------|------|")
    lines.append("| 来源 | `scripts/gen_dataset.py` 配置化生成，**脱敏合成**，非真实病人数据 |")
    lines.append("| 生成参数 | `--visits 300 --seed 42`（同 seed 逐字节一致，哈希见 `MANIFEST.sha256`） |")
    lines.append(f"| 产物目录 | `{summary.get('dir')}` |")
    lines.append(
        "| 规模 | "
        f"住院 {summary.get('visits', '—')} 例 · 文书事件 {summary.get('docs', '—')} 条 · "
        f"医嘱 {summary.get('orders', '—')} 条 · 危急值 {summary.get('criticals', '—')} 条 |"
    )
    lines.append(
        "| 已知时序问题样本 | "
        f"{summary.get('labels', '—')} 条（术前讨论晚于手术医嘱 / 会诊超 24 小时 / "
        "危急值缺复读记录 / 查房频次不足 四类各 ≥40 例） |"
    )
    lines.append(
        f"| 缺字段样本 | {summary.get('gaps', '—')} 条（急诊豁免标志 / 会诊紧急度 / "
        "手术分级 / 危急值通知医师事件源） |"
    )
    lines.append("| 脱敏口径 | 不含患者姓名、身份证与真实住院号；住院号一律 `<SYNTH_VISIT_xxxx>` 占位 |")
    lines.append("| 许可证 | 本项目自有产物，随仓库发布 |")
    lines.append("")
    lines.append("### 字段与院内只读视图的对应")
    lines.append("")
    lines.append("| 产物 | 对应的院内视图 | 说明 |")
    lines.append("|------|----------------|------|")
    lines.append("| `visits.csv` | `v_ip_visit` | 住院根实体，后接院内上下文字段（急诊豁免标志等） |")
    lines.append("| `doc_events.csv` | `v_ip_doc` | 文书事件，含非制度节点文书（判定内核只认制度节点） |")
    lines.append("| `orders.csv` | `v_ip_order` | 医嘱，后接条款表声明的会诊紧急度与手术分级 |")
    lines.append("| `critical_results.csv` | `v_lab_critical_result` | 危急值报告、接收、处置与核对签字 |")
    lines.append("| `labels.csv` | —— | 已知时序问题样本的真值标签（只做规模与鲁棒性验证） |")
    lines.append("| `context_gaps.csv` | —— | 上下文字段缺失清单 |")
    lines.append("| `batch_export.xlsx` / `batch_export_gb18030.csv` | 批次 xlsx 投递形态 | 真实形态脏点样例（多表头、合并单元格、尾随空列、脏行、日期为文本、住院号补零与科学计数法、GB18030 生僻字） |")
    lines.append("")
    lines.append("### 为什么不用真实院内数据")
    lines.append("")
    lines.append(
        "本轮 HIS/EMR 只读视图、院内主数据 MDM 与医务科整改单系统均未开放凭据，"
        "取数适配层只跑通了真实驱动与真实协议的失败分支与替身协议一致性。"
        "**本产品没有拿到任何真实住院数据**，验证数据全部来自上面的合成产物。"
    )
    lines.append("")
    lines.append("## 二、公开数据集来源登记")
    lines.append("")
    if offline:
        lines.append(
            "本次以 `--offline` 运行，**未发起任何网络请求**（内网或离线机上的常规用法）。"
        )
        lines.append("")
    else:
        lines.append(
            f"本次探测 {len(results)} 个候选公开数据集，其中 {reachable} 个可访问。"
            "探测只取可达性与元数据，不下载大体量数据。"
        )
        lines.append("")
    lines.append("| 数据集 | 许可 | 字段贴合度 | 可达性 | 结论 |")
    lines.append("|--------|------|------------|--------|------|")
    for candidate, info in results:
        detail = info["detail"]
        conclusion = {
            "可访问": "可作为参照",
            "受限": "本轮不采用（访问受限，原因见可达性列）",
        }.get(info["status"], "本轮不采用（原因见可达性列）")
        lines.append(
            f"| {candidate.name} | {candidate.license} | {candidate.field_fit} | "
            f"{info['status']}（{detail}） | {conclusion} |"
        )
    lines.append("")
    lines.append("### 各来源的用途")
    lines.append("")
    for candidate, _info in results:
        lines.append(f"- **{candidate.name}**：{candidate.usage}")
        lines.append(f"  - 地址：{candidate.url}")
    lines.append("")
    lines.append("### 断网降级说明")
    lines.append("")
    lines.append(
        "任一候选探测失败都只降级为「不可达 + 错误摘要」，脚本照旧产出本文件并以退出码 0 结束；"
        "本轮实际使用的合成数据集与公开数据集**没有依赖关系**，断网不影响验证流程。"
    )
    lines.append("")
    lines.append("## 三、隔离纪律")
    lines.append("")
    lines.append(
        "- 合成产物只落在 `tests/stress/`，**不参与通过判定**；"
        "判定质量（precision / recall / 拒判率）只认 `tests/gold/` 的人工标注集。"
    )
    lines.append(
        "- 合成数据由生成器产出，**不得**反过来当金标准：生成器按规则造数，规则当然全过。"
    )
    lines.append(
        "- 合成数据的准确率**不得**当成判定质量对外报；压力集只用于规模、性能与鲁棒性。"
    )
    lines.append(
        "- 接入真实院内台账后，按 `tests/gold/case_schema.json` 逐例替换标注集，"
        "判定门槛与对拍脚本都不用动。"
    )
    lines.append("")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="登记公开数据集来源与许可证")
    parser.add_argument(
        "--out",
        default=str(DEFAULT_DOC),
        help=f"文档输出路径，默认 {DEFAULT_DOC}",
    )
    parser.add_argument(
        "--synth-dir",
        default=str(DEFAULT_SYNTH_DIR),
        help=f"合成数据集目录，默认 {DEFAULT_SYNTH_DIR}",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="不发起网络请求（内网 / 离线机），全部候选记为未探测",
    )
    parser.add_argument("--timeout", type=float, default=6.0, help="单次请求超时秒数")
    args = parser.parse_args(argv)

    results: List[Tuple[Candidate, Dict[str, str]]] = []
    offline = bool(args.offline)
    for candidate in CANDIDATES:
        if offline:
            info = {
                "status": "未探测",
                "detail": "离线模式，未发起请求",
                "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
        else:
            info = probe(candidate, args.timeout)
        results.append((candidate, info))
        print(f"  {candidate.name}：{info['status']}（{info['detail']}）")

    if not offline and not any(info["status"] == "可访问" for _c, info in results):
        print(
            "公开数据集全部不可达，已自动降级为本地合成数据集继续（不中断流程）；"
            "来源与许可证登记仍会写进文档。"
        )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        render_doc(results, Path(args.synth_dir), offline), encoding="utf-8"
    )
    print(f"已写入 {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
