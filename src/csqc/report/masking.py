"""住院号脱敏规则。

《核心制度执行链核查表》是要**交出去的材料**——进等级评审、进内部自查、
可能还会被上级检查组翻到。材料里带完整住院号，等于把一份可定位到人的
清单发出去；带患者姓名、身份证更是不行。

因此本模块定下一条**院内脱敏规则**，所有导出材料共用：

* **住院号**：保留**前 4 位**（通常含年份与院区段，够质控科按批次分组统计），
  其余位**等长**替换成 ``*``——位数不变，看得出原来是多少位，不会因为
  「长度变了」而反推出原号；
* **患者姓名 / 身份证 / 手机号**：**一律不进材料**。产品内部结构
  （:class:`~csqc.models.VisitDocEvent`）本来就不带这些字段，导出时也不
  引入；明细经院内权限体系调阅，不靠导出文件传递。

为什么保留前 4 位而不是全掩：全掩之后，同一个批次里两列住院号在材料上
无法区分，质控科点名核对时无从下手。保留前 4 位是院内材料里常见的做法
——**够分组，不够定位**。真要定位明细，凭 doc_id 在院内系统里查。

掩码是**单向**的：材料本身不能还原完整住院号，回查要走院内权限。
"""

from __future__ import annotations

#: 住院号保留的前缀位数。
MASK_KEEP_PREFIX = 4

#: 掩码字符。
MASK_CHAR = "*"

#: 脱敏规则的一句话说明（写进核查表的「统计口径」，让看材料的人知道口径）。
MASK_RULE_TEXT = (
    f"脱敏规则：住院号保留前 {MASK_KEEP_PREFIX} 位，其余等长掩码为 {MASK_CHAR}；"
    "材料不含患者姓名、身份证与手机号，明细经院内权限体系调阅"
)


def mask_visit_no(visit_no: str, *, keep: int = MASK_KEEP_PREFIX) -> str:
    """按院内脱敏规则掩码住院号。

    Args:
        visit_no: 住院号（可为补零或科学计数法形态，本函数不负责归一）。
        keep: 保留的前缀位数；默认 :data:`MASK_KEEP_PREFIX`。

    Returns:
        掩码后的住院号。**长度与原号相同**；位数不超过 ``keep`` 时整体掩码；
        空号返回空串。

    Examples:
        >>> mask_visit_no("123456")
        '1234**'
        >>> mask_visit_no("345")
        '***'
        >>> mask_visit_no("")
        ''
    """
    text = str(visit_no or "").strip()
    if not text:
        return ""
    if keep <= 0 or len(text) <= keep:
        return MASK_CHAR * len(text)
    return text[:keep] + MASK_CHAR * (len(text) - keep)


__all__ = ["MASK_CHAR", "MASK_KEEP_PREFIX", "MASK_RULE_TEXT", "mask_visit_no"]
