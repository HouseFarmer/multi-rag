/**
 * 前端权限点判定。
 *
 * 取值必须与后端 `backend/app/permissions.py` 的 Permission 一致（登录响应里的 `perms`）。
 * 判定只信后端下发的 `perms`：老会话没有该字段时一律视为无权限，
 * 绝不能靠 `role` 猜 —— 前后端判定标准必须完全一致。
 */

export type Permission =
  | "doc:read"
  | "doc:upload"
  | "doc:delete"
  | "doc:download"
  | "dept:read"
  | "dept:assign"
  | "qa:ask"
  | "qa:feedback"
  | "qa:history"
  | "graph:read"
  | "audit:read";

export interface SessionUser {
  token?: string;
  username?: string;
  role?: string;
  dept_id?: string | null;
  dept_name?: string | null;
  perms?: string[];
}

export function can(user: SessionUser | null | undefined, permission: Permission): boolean {
  return Array.isArray(user?.perms) && user.perms.includes(permission);
}
