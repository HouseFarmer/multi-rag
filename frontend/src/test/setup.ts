// 测试环境准备：注入 jest-dom 断言（toBeInTheDocument 等）
import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

afterEach(() => {
  cleanup();
});
