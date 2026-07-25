/* eslint-env node */

/**
 * ESLint configuration.
 *
 * `eslint-config-prettier` is last on purpose: it disables every stylistic rule
 * that would otherwise fight with Prettier. Formatting is Prettier's job;
 * ESLint's job is correctness.
 */
module.exports = {
  root: true,
  env: { browser: true, es2022: true },
  extends: [
    'eslint:recommended',
    'plugin:@typescript-eslint/recommended',
    'plugin:@typescript-eslint/recommended-requiring-type-checking',
    'plugin:react-hooks/recommended',
    'prettier',
  ],
  parser: '@typescript-eslint/parser',
  parserOptions: {
    ecmaVersion: 'latest',
    sourceType: 'module',
    // Type-aware linting. Slower, but it is the only way rules like
    // `no-floating-promises` (below) can work at all -- and an unawaited
    // promise is one of the most common real bugs in async React code.
    project: ['./tsconfig.json', './tsconfig.node.json'],
    tsconfigRootDir: __dirname,
  },
  plugins: ['@typescript-eslint', 'react-refresh'],
  ignorePatterns: ['dist', 'coverage', 'node_modules', '.eslintrc.cjs', '*.config.js'],
  rules: {
    // Fast Refresh only works when a module exports components exclusively.
    'react-refresh/only-export-components': ['warn', { allowConstantExport: true }],

    // An unhandled rejection in a browser is silent; this rule makes it a
    // build failure instead. Use `void promise` to opt out explicitly.
    '@typescript-eslint/no-floating-promises': 'error',
    '@typescript-eslint/no-misused-promises': [
      'error',
      // Passing an async function to onClick is idiomatic and safe.
      { checksVoidReturn: { attributes: false } },
    ],

    '@typescript-eslint/no-unused-vars': [
      'error',
      { argsIgnorePattern: '^_', varsIgnorePattern: '^_' },
    ],
    '@typescript-eslint/consistent-type-imports': [
      'error',
      { prefer: 'type-imports', fixStyle: 'inline-type-imports' },
    ],
    '@typescript-eslint/no-explicit-any': 'error',

    // `console.log` left in production code leaks internals to anyone with the
    // devtools open. warn/error are allowed for genuine diagnostics.
    'no-console': ['error', { allow: ['warn', 'error'] }],
    eqeqeq: ['error', 'always', { null: 'ignore' }],
    'no-debugger': 'error',
  },
  overrides: [
    {
      files: ['**/*.test.ts', '**/*.test.tsx', 'src/test/**'],
      env: { node: true },
      rules: {
        // Tests legitimately assert on loosely-typed mock payloads.
        '@typescript-eslint/no-unsafe-assignment': 'off',
        '@typescript-eslint/no-unsafe-member-access': 'off',
        '@typescript-eslint/no-unsafe-argument': 'off',
        '@typescript-eslint/no-non-null-assertion': 'off',
      },
    },
  ],
};
