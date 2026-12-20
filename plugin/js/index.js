/**
 * 手册雷达（Datasheet Radar）扩展入口。
 *
 * 导出契约（从内置扩展 eext-common 的构建产物反推）：
 *   esbuild --global-name=edaEsbuildExportName
 *   → 顶层 var 挂到全局，运行时按 manifest 里 headerMenus 的 registerFn 取函数。
 * 因此这里必须把导出对象挂在 globalThis.edaEsbuildExportName 上。
 */
"use strict";

var DatasheetRadar = (function () {
  var VERSION = "0.1.5";
  var PANEL_ID = "datasheetRadarPanel";
  var PANEL_HTML = "/iframe/panel.html";

  function log(msg) {
    try { console.log("[DatasheetRadar] " + msg); } catch (e) { /* ignore */ }
  }

  function toast(msg) {
    try { return eda.sys_ToastMessage.showMessage(msg); } catch (e) { return false; }
  }

  function envInfo() {
    try {
      var v = eda.sys_Environment.getEditorCurrentVersion();
      return String(v) + (eda.sys_Environment.isClient() ? " (client)" : " (web)");
    } catch (e) { return "unknown"; }
  }

  /** 扩展激活时调用（manifest.activationEvents 触发）。 */
  function activate(trigger) {
    log("activate via " + trigger + ", version " + VERSION);
    try {
      globalThis.__DATASHEET_RADAR__ = { version: VERSION, editor: envInfo() };
    } catch (e) { /* ignore */ }
  }

  /** 菜单项点击：打开面板（manifest.headerMenus 的 registerFn 指向本函数）。 */
  async function openPanel() {
    log("openPanel()");
    try {
      var ok = await eda.sys_IFrame.openIFrame(PANEL_HTML, 620, 580, PANEL_ID, {
        title: "手册雷达",
        minimizeButton: true,
        maximizeButton: true,
        grayscaleMask: false
      });
      log("openIFrame -> " + ok);
      if (!ok) toast("面板未能打开（openIFrame 返回 false）");
    } catch (e) {
      log("openIFrame failed: " + e);
      toast("面板打开失败：" + e);
    }
  }

  return {
    activate: activate,
    openPanel: openPanel,
    version: VERSION
  };
})();

if (typeof globalThis !== "undefined") {
  globalThis.edaEsbuildExportName = DatasheetRadar;
} else if (typeof window !== "undefined") {
  window.edaEsbuildExportName = DatasheetRadar;
}