/**
 * PostCSS pipeline. Vite picks this up automatically.
 *
 * Order matters: Tailwind expands its directives into real CSS first, then
 * autoprefixer adds vendor prefixes based on the browserslist targets.
 */
export default {
  plugins: {
    tailwindcss: {},
    autoprefixer: {},
  },
};
