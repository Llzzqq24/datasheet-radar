/**
 * 把"参考电路描述"落成可编辑原理图。
 *
 * 本文件由 tools/generate_circuit.py 拼在 SPEC 定义之后，作为 invoke 的函数体执行。
 * SPEC: { code, title, parts:[{ref,cid,value,role}], nets:[{name,pins:["U1.4",...]}] }
 *
 * 做法与 555 板一致（已验证 25 器件 / 17 网络 / 0 error）：
 *   放器件 → 读每个引脚的真实坐标 → 从引脚向外画一段短导线并打网络名
 *   网络名相同的导线自动连通，不需要精确布线。
 * 目的页：新建一张原理图（不污染当前工程已有页面）。
 */
"use strict";

const log = [];
const dir = { left: [-1, 0], right: [1, 0], top: [0, 1], bottom: [0, -1] };

const cur = await eda.dmt_Project.getCurrentProjectInfo();
if (!cur) throw new Error("没有打开的工程");
const projectId = cur.uuid;

// 新建原理图（自带一页 P1），避免改动用户已有页面
const schUuid = await eda.dmt_Schematic.createSchematic();
if (!schUuid) throw new Error("createSchematic 返回空");
await eda.dmt_Project.waitForReady().catch(() => false);
const all = await eda.dmt_Schematic.getAllSchematicsInfo();
const sch = all.find(s => s.uuid === schUuid) || all[all.length - 1];
const pageObj = (sch.page && sch.page[0]) || null;
const pageName = (pageObj && pageObj.name) || "P1";
const identity = { projectId, schematicName: sch.name, pageName };
log.push("schematic=" + sch.name + " page=" + pageName);

async function deviceOf(cid) {
  let d = await eda.lib_Device.getByLcscIds(cid);
  d = Array.isArray(d) ? d[0] : d;
  if (!d) throw new Error("查不到器件 " + cid);
  return { name: d.name, libraryUuid: d.libraryUuid };
}

// 主芯片
const placed = [];
const mainDev = await deviceOf(SPEC.code);
const mainAdd = await eda.sch_SourcePrimitiveComponent.add({
  ...identity, libraryUuid: mainDev.libraryUuid, name: mainDev.name,
  x: 520, y: 620, designator: "U1", rotation: 0
});
if (!mainAdd.ok) throw new Error("放主芯片失败: " + (mainAdd.error && mainAdd.error.message));
placed.push({ ref: "U1", id: mainAdd.value.primitiveId });

// 外围器件：网格摆放
const cols = [110, 230, 350, 470];
const rows = [820, 700];
for (let i = 0; i < SPEC.parts.length; i++) {
  const p = SPEC.parts[i];
  const dev = await deviceOf(p.cid);
  const x = cols[i % cols.length];
  const y = rows[Math.floor(i / cols.length)] || 100;
  const add = await eda.sch_SourcePrimitiveComponent.add({
    ...identity, libraryUuid: dev.libraryUuid, name: dev.name,
    x, y, designator: p.ref, rotation: 0
  });
  if (!add.ok) { log.push("放 " + p.ref + " 失败: " + (add.error && add.error.code)); continue; }
  placed.push({ ref: p.ref, id: add.value.primitiveId });
}
log.push("placed=" + placed.length);

// 期望网络表：ref.pin → net
const want = {};
for (const n of SPEC.nets) {
  for (const refpin of n.pins) want[refpin.toUpperCase()] = n.name;
}

// 读引脚几何 → 引出线 + 网络名
let wires = 0;
const missing = [];
for (const pr of placed) {
  const geo = await eda.sch_SourcePin.getGeometry({ ...identity, primitiveId: pr.id });
  if (!geo.ok) continue;
  for (const pin of (geo.value || [])) {
    const key = (pr.ref + "." + String(pin.pinNumber)).toUpperCase();
    const net = want[key];
    if (!net) continue;
    const d = dir[pin.side] || [1, 0];
    const w = await eda.sch_SourcePrimitiveWire.add({
      ...identity,
      line: [[pin.x, pin.y], [pin.x + d[0] * 20, pin.y + d[1] * 20]],
      net
    });
    if (w.ok) wires++; else missing.push(key);
  }
}
log.push("wires=" + wires + " unwired=" + missing.length);

await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 60000 });

// 导网表前必须把新建的原理图页打开并等文档就绪，否则 getNetlist 读到的是空（实测过）
if (pageObj && pageObj.uuid) {
  const tabId = await eda.dmt_EditorControl.openDocument(pageObj.uuid);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId, 60000);
}
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 }).catch(() => null);

// 自校验：导出网表，检查各网络是否存在且有成员
let nl = "";
try { nl = await eda.sch_Netlist.getNetlist("Protel2"); } catch (e) { log.push("netlist err: " + e); }
const netsFound = {};
let curNet = null;
for (const raw of (nl || "").split(/\r?\n/)) {
  const ln = raw.trim();
  if (ln === "(") { curNet = { name: null, count: 0 }; continue; }
  if (ln === ")") { if (curNet && curNet.name) netsFound[curNet.name] = curNet.count; curNet = null; continue; }
  if (curNet && curNet.name === null) { curNet.name = ln; continue; }
  if (curNet && curNet.name) curNet.count++;
}

const checked = SPEC.nets.map(n => ({
  net: n.name, expect: n.pins.length, found: netsFound[n.name] || 0
}));

return {
  ok: true, code: SPEC.code, schematic: sch.name, page: pageName,
  placed: placed.length, wires, missing, nets: checked, log
};