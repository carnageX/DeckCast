import deckyPlugin from "@decky/rollup";

// Decky Loader v3.3.1 loads a plugin's frontend via native dynamic
//   import(`http://127.0.0.1:1337/plugins/<name>/dist/index.js`)
// and then reads `plugin_exports.default()` -- i.e. it REQUIRES an ES module
// whose default export is a function.  (See plugin_loader/frontend/src/
// plugin-loader.tsx, importReactPlugin, case PluginLoadType.ESMODULE_V1.)
//
// @decky/rollup@1.0.2 already outputs `format: "esm"` with `exports: "default"`,
// which is exactly what Decky v3.3.1 wants, so we use the helper as-is.  (Do
// NOT switch this to UMD/IIFE - that is what the "Unexpected token 'export'"
// error looks like, and a UMD bundle has no default export for Decky to call.)
export default deckyPlugin({
  // Add your extra Rollup options here
});
