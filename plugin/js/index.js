/**
 * 手册雷达（Datasheet Radar）扩展入口。
 *
 * 导出契约（从内置扩展 eext-common 的构建产物反推）：
 *   esbuild --global-name=edaEsbuildExportName
 *   → 顶层 var 挂到全局，运行时按 manifest 里 headerMenus 的 registerFn 取函数。
 */
"use strict";

var DatasheetRadar = (function () {
  var VERSION = "0.1.11";
  var PANEL_ID = "datasheetRadarPanel";
  var PANEL_HTML = "/iframe/panel.html";
  var PORTS = [8731, 8765];
  var MARK = "datasheet-radar-sidecar";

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

  /**
   * 扩展入口里的 fetch() 被客户端禁用了（"扩展内 fetch() 方法已被禁用"），
   * 必须走 eda.sys_ClientUrl.request —— 实测对 localhost 可用。
   * 面板是 iframe，可以用原生 fetch，两边不一样。
   */
  async function httpJson(url) {
    const r = await eda.sys_ClientUrl.request(url, "GET");
    const txt = await r.text();
    return JSON.parse(txt);
  }

  async function findSidecar() {
    var lastErr = null;
    for (var i = 0; i < PORTS.length; i++) {
      try {
        var j = await httpJson("http://127.0.0.1:" + PORTS[i] + "/ping");
        if (j && j.service === MARK) return { port: PORTS[i] };
      } catch (e) {
        lastErr = String(e && e.message || e);
      }
    }
    return { port: null, error: lastErr || "no-service" };
  }

  /** 把"没找到服务"的原因讲清楚，别一律说成"请启动 sidecar"。 */
  function hintFor(err) {
    var s = String(err || "");
    if (/外部交互|交互权限|权限|permission/i.test(s)) {
      return "请在「扩展管理器 → 手册雷达 → 配置」里勾选「允许外部交互」后重试";
    }
    if (/fetch|禁用/i.test(s)) {
      return "扩展内请求被禁用：" + s.slice(0, 80);
    }
    return "找不到本地解析服务：请先运行 start_sidecar.bat";
  }

  /** 扩展激活时调用（manifest.activationEvents 触发）。 */
  function activate(trigger) {
    log("activate via " + trigger + ", version " + VERSION);
    try {
      globalThis.__DATASHEET_RADAR__ = { version: VERSION, editor: envInfo() };
    } catch (e) { /* ignore */ }
  }

  /** 菜单项点击：打开面板。 */
  async function openPanel() {
    log("openPanel()");
    try {
      var ok = await eda.sys_IFrame.openIFrame(PANEL_HTML, 700, 640, PANEL_ID, {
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

  // ---------------------------------------------------------------- 落图
  async function deviceOf(cid) {
    var d = await eda.lib_Device.getByLcscIds(cid);
    d = Array.isArray(d) ? d[0] : d;
    if (!d) throw new Error("查不到器件 " + cid);
    return { name: d.name, libraryUuid: d.libraryUuid };
  }

  /** 把参考电路描述画进当前工程的新原理图。与 tools/draw_circuit.js 同一套做法。 */
  async function drawSpec(spec) {
    var cur = await eda.dmt_Project.getCurrentProjectInfo();
    if (!cur) throw new Error("没有打开的工程");
    var projectId = cur.uuid;

    var schUuid = await eda.dmt_Schematic.createSchematic();
    if (!schUuid) throw new Error("createSchematic 失败");
    await eda.dmt_Project.waitForReady().catch(function () {});
    var all = await eda.dmt_Schematic.getAllSchematicsInfo();
    var sch = null;
    for (var i = 0; i < all.length; i++) if (all[i].uuid === schUuid) sch = all[i];
    if (!sch) sch = all[all.length - 1];
    var pageObj = (sch.page && sch.page[0]) || null;
    var identity = { projectId: projectId, schematicName: sch.name, pageName: (pageObj && pageObj.name) || "P1" };

    var placed = [];
    var mainDev = await deviceOf(spec.code);
    var mainAdd = await eda.sch_SourcePrimitiveComponent.add({
      ...identity, libraryUuid: mainDev.libraryUuid, name: mainDev.name,
      x: 520, y: 620, designator: "U1", rotation: 0
    });
    if (!mainAdd.ok) throw new Error("放主芯片失败: " + (mainAdd.error && mainAdd.error.message));
    placed.push({ ref: "U1", id: mainAdd.value.primitiveId });

    var cols = [110, 230, 350, 470];
    var rows = [820, 700];
    for (var p = 0; p < spec.parts.length; p++) {
      var part = spec.parts[p];
      var dev = await deviceOf(part.cid);
      var x = cols[p % cols.length];
      var y = rows[Math.floor(p / cols.length)] || 100;
      var add = await eda.sch_SourcePrimitiveComponent.add({
        ...identity, libraryUuid: dev.libraryUuid, name: dev.name,
        x: x, y: y, designator: part.ref, rotation: 0
      });
      if (add.ok) placed.push({ ref: part.ref, id: add.value.primitiveId });
    }

    var want = {};
    for (var n = 0; n < spec.nets.length; n++) {
      var net = spec.nets[n];
      for (var k = 0; k < net.pins.length; k++) want[net.pins[k].toUpperCase()] = net.name;
    }

    var dir = { left: [-1, 0], right: [1, 0], top: [0, 1], bottom: [0, -1] };
    var wires = 0, unwired = 0;
    for (var m = 0; m < placed.length; m++) {
      var pr = placed[m];
      var geo = await eda.sch_SourcePin.getGeometry({ ...identity, primitiveId: pr.id });
      if (!geo.ok) continue;
      var pins = geo.value || [];
      for (var q = 0; q < pins.length; q++) {
        var pin = pins[q];
        var key = (pr.ref + "." + String(pin.pinNumber)).toUpperCase();
        var netName = want[key];
        if (!netName) continue;
        var d = dir[pin.side] || [1, 0];
        var w = await eda.sch_SourcePrimitiveWire.add({
          ...identity,
          line: [[pin.x, pin.y], [pin.x + d[0] * 20, pin.y + d[1] * 20]],
          net: netName
        });
        if (w.ok) wires++; else unwired++;
      }
    }

    await eda.sch_SourceDocument.waitForPersistReady({ projectId: projectId, timeoutMs: 60000 });
    if (pageObj && pageObj.uuid) {
      var tabId = await eda.dmt_EditorControl.openDocument(pageObj.uuid);
      if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId, 60000);
    }
    await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 }).catch(function () {});

    var nl = "";
    try { nl = await eda.sch_Netlist.getNetlist("Protel2"); } catch (e) {}
    var found = {};
    var cn = null;
    var lines = (nl || "").split(/\r?\n/);
    for (var t = 0; t < lines.length; t++) {
      var ln = lines[t].trim();
      if (ln === "(") { cn = { name: null, c: 0 }; continue; }
      if (ln === ")") { if (cn && cn.name) found[cn.name] = cn.c; cn = null; continue; }
      if (cn && cn.name === null) { cn.name = ln; continue; }
      if (cn && cn.name) cn.c++;
    }
    var okNets = 0, badNets = [];
    for (var s = 0; s < spec.nets.length; s++) {
      var nm = spec.nets[s].name;
      var exp = spec.nets[s].pins.length;
      if ((found[nm] || 0) === exp) okNets++;
      else badNets.push(nm + "(" + (found[nm] || 0) + "/" + exp + ")");
    }

    return {
      schematic: sch.name, page: identity.pageName, placed: placed.length,
      wires: wires, unwired: unwired, okNets: okNets, totalNets: spec.nets.length, badNets: badNets
    };
  }

  /** 菜单项点击：把上次在面板里查询的器件画成参考电路。 */
  async function drawCircuit() {
    log("drawCircuit()");
    try {
      var found = await findSidecar();
      var port = found && found.port;
      if (!port) { toast(hintFor(found && found.error)); return; }
      var sr = await httpJson("http://127.0.0.1:" + port + "/ui-state");
      var sj = sr;
      var st = (sj && sj.state) || {};
      if (!st.code || !st.pdf) {
        toast("请先在「手册雷达」面板里查询一个器件");
        return;
      }
      toast("正在解析手册并生成参考电路…");
      var spec = await httpJson("http://127.0.0.1:" + port + "/circuit?code=" +
        encodeURIComponent(st.code) + "&pdf=" + encodeURIComponent(st.pdf));
      if (!spec.ok) {
        toast("无法生成参考电路：" + (spec.message || spec.error || "未知原因"));
        return;
      }
      var res = await drawSpec(spec);
      log("drawCircuit result " + JSON.stringify(res));
      var tail = res.badNets.length ? "；异常网络 " + res.badNets.join(", ") : "";
      toast("已生成参考电路：" + res.placed + " 个器件 / " + res.wires + " 条线 / " +
        res.okNets + "/" + res.totalNets + " 个网络校验通过" + tail);
    } catch (e) {
      log("drawCircuit failed: " + e);
      toast("落图失败：" + e);
    }
  }

  return {
    activate: activate,
    openPanel: openPanel,
    drawCircuit: drawCircuit,
    version: VERSION
  };
})();

if (typeof globalThis !== "undefined") {
  globalThis.edaEsbuildExportName = DatasheetRadar;
} else if (typeof window !== "undefined") {
  window.edaEsbuildExportName = DatasheetRadar;
}