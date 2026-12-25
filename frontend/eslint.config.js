import js from "@eslint/js";
import reactHooks from "eslint-plugin-react-hooks";
import tseslint from "typescript-eslint";

export default tseslint.config(
  { ignores: ["dist", "node_modules"] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ["**/*.{ts,tsx}"],
    plugins: { "react-hooks": reactHooks },
    rules: {
      ...reactHooks.configs.recommended.rules,
      // 这个项目里后端返回的数据结构用 any 承接，先不强制建模
      "@typescript-eslint/no-explicit-any": "off",
      // 未使用变量只提示，避免阻塞（历史代码里仍有残留）
      "@typescript-eslint/no-unused-vars": [
        "warn",
        { argsIgnorePattern: "^_", varsIgnorePattern: "^_" },
      ],
      // 浏览器 API（localStorage/sessionStorage）的 try/catch 空块是刻意写法
      "no-empty": "off",
    },
  },
);
