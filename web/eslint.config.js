import tseslint from "@typescript-eslint/eslint-plugin";
import tsParser from "@typescript-eslint/parser";
import reactHooks from "eslint-plugin-react-hooks";
import jsxA11y from "eslint-plugin-jsx-a11y";

export default [
  {
    ignores: ["node_modules/**", "dist/**", "ui/**", "vite.config.ts"],
  },
  {
    files: ["src/**/*.{ts,tsx}"],
    languageOptions: {
      parser: tsParser,
      parserOptions: {
        ecmaVersion: "latest",
        sourceType: "module",
        ecmaFeatures: { jsx: true },
        projectService: true,
        tsconfigRootDir: import.meta.dirname,
      },
    },
    plugins: {
      "@typescript-eslint": tseslint,
      "react-hooks": reactHooks,
      "jsx-a11y": jsxA11y,
    },
    rules: {
      "@typescript-eslint/no-unused-vars": [
        "error",
        { varsIgnorePattern: "^_", argsIgnorePattern: "^_" },
      ],
      "@typescript-eslint/no-empty-object-type": "off",
      // A promise nobody awaits fails without anyone seeing it. `void p` is
      // the one way to say it is deliberate.
      "@typescript-eslint/no-floating-promises": "error",
      // Only these two of the plugin's rules: its compiler-backed ones judge
      // React-compiler readiness, which this app is not asking for.
      "react-hooks/rules-of-hooks": "error",
      "react-hooks/exhaustive-deps": "error",
      // The plugin's recommended set. Where a rule does not fit, the line
      // says why next to its disable.
      ...jsxA11y.flatConfigs.recommended.rules,
      // A label here wraps its input and a few spans of text; the default
      // depth of two does not reach the text.
      "jsx-a11y/label-has-associated-control": ["error", { depth: 4 }],
    },
  },
];
