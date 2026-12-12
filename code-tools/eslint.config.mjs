// The app's default ESLint config: used for a JS/TS file in a project that
// has no ESLint of its own (server/code_tools/eslint.py). The recommended
// rules of ESLint and typescript-eslint, for browser and Node code.
import js from '@eslint/js';
import { defineConfig } from 'eslint/config';
import globals from 'globals';
import tseslint from 'typescript-eslint';

const languageOptions = {
  ecmaVersion: 'latest',
  sourceType: 'module',
  globals: { ...globals.browser, ...globals.node },
  parserOptions: { ecmaFeatures: { jsx: true } },
};

export default defineConfig(
  {
    files: ['**/*.{js,jsx,mjs,cjs}'],
    extends: [js.configs.recommended],
    languageOptions,
  },
  {
    files: ['**/*.{ts,tsx,mts,cts}'],
    extends: [js.configs.recommended, tseslint.configs.recommended],
    languageOptions,
  },
);
