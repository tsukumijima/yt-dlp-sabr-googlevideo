// ESLint configuration for the Deno helper (yt_dlp_sabr_googlevideo/deno/)
// Style rules: 4-space indent, single quotes and semicolons.
// Deno resolves the npm: imports itself, so only syntax and style are checked here and `deno check` covers the types.
// package.json pins TypeScript to 6.0, the newest release that typescript-eslint supports (TypeScript 7 has no JavaScript API).

import js from '@eslint/js';
import stylistic from '@stylistic/eslint-plugin';
import importX from 'eslint-plugin-import-x';
import unusedImports from 'eslint-plugin-unused-imports';
import tseslint from 'typescript-eslint';

export default tseslint.config(
    {
        ignores: ['.venv/**', 'node_modules/**', 'dist/**'],
    },
    js.configs.recommended,
    ...tseslint.configs.recommended,
    {
        files: ['**/*.{ts,mjs}'],
        languageOptions: {
            ecmaVersion: 'latest',
            sourceType: 'module',
            globals: {
                Deno: 'readonly',
            },
        },
        plugins: {
            '@stylistic': stylistic,
            'import-x': importX,
            'unused-imports': unusedImports,
        },
        rules: {
            '@stylistic/comma-dangle': ['error', {
                'objects': 'always-multiline',
                'arrays': 'always-multiline',
                'imports': 'always-multiline',
                'exports': 'always-multiline',
                'functions': 'only-multiline',
            }],
            '@stylistic/indent': ['error', 4, { SwitchCase: 1 }],
            '@stylistic/no-trailing-spaces': 'error',
            '@stylistic/quotes': ['error', 'single'],
            '@stylistic/semi': ['error', 'always'],
            '@typescript-eslint/no-explicit-any': 'off',
            '@typescript-eslint/no-unused-vars': 'off',
            '@typescript-eslint/triple-slash-reference': 'off',
            'import-x/order': [
                'warn',
                {
                    'alphabetize': { 'order': 'asc', 'caseInsensitive': true },
                    'groups': ['builtin', 'external', 'internal', 'parent', 'sibling', 'index', 'object', 'type'],
                    'newlines-between': 'always',
                    'pathGroupsExcludedImportTypes': ['builtin'],
                },
            ],
            'unused-imports/no-unused-imports': 'warn',
            'no-constant-condition': ['error', { 'checkLoops': false }],
            'no-irregular-whitespace': 'off',
            'no-unused-vars': 'off',
        },
    },
);
