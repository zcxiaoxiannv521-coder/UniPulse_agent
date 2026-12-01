"""B 运维：企业微信 UserID 与团队用户绑定/解绑。

只在服务器上由 B 的部署者执行，不暴露 HTTP 接口。

用法：
    python -m scripts.bind_wecom --wecom-userid zhangsan --user-id us_demo_a
    python -m scripts.bind_wecom --unbind --wecom-userid zhangsan
    python -m scripts.bind_wecom --unbind --user-id us_demo_a
    python -m scripts.bind_wecom ... --db /path/to/unipulse.db   # 测试/迁移用

退出码：0 成功或无变化；2 参数/冲突/数据问题。
不打印 Token、密钥或完整用户隐私。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from database.connection import DB_PATH, get_connection, init_db


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="绑定/解绑企业微信 UserID")
    parser.add_argument("--wecom-userid", help="企业微信 UserID")
    parser.add_argument("--user-id", help="B 的用户 ID，如 us_demo_a")
    parser.add_argument("--unbind", action="store_true", help="解除绑定而不是绑定")
    parser.add_argument("--db", default=str(DB_PATH), help="数据库路径（默认 data/unipulse.db）")
    return parser


def _bind(db_path: Path, wecom: str, user_id: str) -> int:
    conn = get_connection(db_path)
    try:
        user = conn.execute(
            "SELECT id, wecom_userid FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if user is None:
            print(f"✗ 用户 {user_id!r} 不存在，未做任何修改。")
            return 2

        owner = conn.execute(
            "SELECT id FROM users WHERE wecom_userid = ?", (wecom,)
        ).fetchone()
        if owner is not None and owner["id"] != user_id:
            print(f"✗ 企微 {wecom!r} 已绑定到其他用户 {owner['id']!r}，未做任何修改。")
            return 2

        if user["wecom_userid"] not in (None, wecom):
            print(
                f"✗ 用户 {user_id!r} 已绑定其他企微 ID，未做任何修改。"
                "如需更换，请先 --unbind 再绑定。"
            )
            return 2

        if user["wecom_userid"] == wecom:
            print(f"= 已绑定，无变化：{wecom!r} ↔ {user_id!r}")
            return 0

        with conn:
            cursor = conn.execute(
                "UPDATE users SET wecom_userid = ? "
                "WHERE id = ? AND wecom_userid IS NULL",
                (wecom, user_id),
            )
        if cursor.rowcount != 1:
            print("✗ 绑定未生效（可能被并发修改），请重试。")
            return 2
        print(f"✓ 已绑定：{wecom!r} ↔ {user_id!r}")
        return 0
    finally:
        conn.close()


def _unbind(db_path: Path, wecom: str | None, user_id: str | None) -> int:
    conn = get_connection(db_path)
    try:
        if wecom:
            row = conn.execute(
                "SELECT id FROM users WHERE wecom_userid = ?", (wecom,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id FROM users WHERE id = ?", (user_id,)
            ).fetchone()

        if row is None:
            print("= 未找到绑定，无变化。")
            return 0

        with conn:
            conn.execute(
                "UPDATE users SET wecom_userid = NULL WHERE id = ?", (row["id"],)
            )
        print(f"✓ 已解绑：{row['id']!r}")
        return 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    if args.unbind:
        if not args.wecom_userid and not args.user_id:
            print("✗ 解绑需要 --wecom-userid 或 --user-id 之一。")
            return 2
        return _unbind(Path(args.db), args.wecom_userid, args.user_id)

    if not args.wecom_userid or not args.user_id:
        print("✗ 绑定需要同时提供 --wecom-userid 和 --user-id。")
        return 2

    init_db(args.db)
    return _bind(Path(args.db), args.wecom_userid, args.user_id)


if __name__ == "__main__":
    sys.exit(main())
