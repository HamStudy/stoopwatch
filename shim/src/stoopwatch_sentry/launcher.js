/* Loaded by Sentry's existing INJECTED_SCRIPT_ASSETS setting. */
(() => {
  const asset = new URL("launcher-module.js", document.currentScript.src);
  import(asset.href).then(({installLauncher}) => installLauncher()).catch(() => {
    console.error("Stoopwatch: the native Seer extension could not load.");
  });
})();
