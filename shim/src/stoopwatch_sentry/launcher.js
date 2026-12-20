/* Loaded by Sentry's existing INJECTED_SCRIPT_ASSETS setting. */
(() => {
  const asset = new URL("launcher-module.js", document.currentScript.src);
  Promise.all([import(asset.href), import(new URL("native-enhancements.js", asset).href)])
    .then(([{installLauncher}, {installNativeEnhancements}]) => {
      installNativeEnhancements(); installLauncher();
    }).catch(() => {
    console.error("Stoopwatch: the native Seer extension could not load.");
  });
})();
