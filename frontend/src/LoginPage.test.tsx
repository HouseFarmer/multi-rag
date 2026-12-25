import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { LoginPage } from "./App";

const SS_USER = "multirag.user";

function mockFetch(status: number, body: unknown) {
  const fn = vi.fn().mockResolvedValue({
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

function submitWith(password: string) {
  fireEvent.change(screen.getByPlaceholderText("密码"), { target: { value: password } });
  fireEvent.click(screen.getByRole("button", { name: "登录" }));
}

afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

describe("LoginPage", () => {
  it("登录成功后写入 sessionStorage 并回调 onLogin", async () => {
    const payload = {
      token: "t1",
      username: "hr",
      role: "editor",
      perms: ["doc:read", "doc:upload"],
    };
    const fetchMock = mockFetch(200, payload);
    const onLogin = vi.fn();

    render(<LoginPage onLogin={onLogin} />);
    submitWith("hr123");

    await waitFor(() => expect(onLogin).toHaveBeenCalledWith(payload));
    expect(JSON.parse(sessionStorage.getItem(SS_USER) || "null")).toEqual(payload);
    // 请求体带上用户输入的用户名（默认 admin）与口令
    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body)).toEqual({ username: "admin", password: "hr123" });
  });

  it("口令错误时提示且不回调 onLogin", async () => {
    mockFetch(401, { detail: "用户名或密码错误" });
    const onLogin = vi.fn();

    render(<LoginPage onLogin={onLogin} />);
    submitWith("wrong");

    expect(await screen.findByText("用户名或密码错误")).toBeInTheDocument();
    expect(onLogin).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(SS_USER)).toBeNull();
  });
});
