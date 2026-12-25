import { describe, expect, it } from "vitest";

import { can, type SessionUser } from "./permissions";

const editor: SessionUser = {
  username: "hr",
  role: "editor",
  perms: ["doc:read", "doc:upload", "doc:delete", "qa:ask"],
};

describe("can", () => {
  it("允许会话里存在的权限点", () => {
    expect(can(editor, "doc:upload")).toBe(true);
    expect(can(editor, "doc:delete")).toBe(true);
  });

  it("拒绝会话里不存在的权限点", () => {
    expect(can(editor, "audit:read")).toBe(false);
    expect(can(editor, "dept:assign")).toBe(false);
  });

  it("老会话没有 perms 时一律无权限，不能按 role 猜", () => {
    expect(can({ username: "admin", role: "admin" }, "audit:read")).toBe(false);
  });

  it("perms 为空数组时全部拒绝", () => {
    expect(can({ username: "admin", role: "admin", perms: [] }, "doc:read")).toBe(false);
  });

  it("user 为 null / undefined 时不抛异常", () => {
    expect(can(null, "doc:read")).toBe(false);
    expect(can(undefined, "doc:read")).toBe(false);
  });
});
