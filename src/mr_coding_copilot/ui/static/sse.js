/* ------------------------------------------------------------------ */
/* 病案首页协同审核工作台 · EventSource 客户端                           */
/* ------------------------------------------------------------------ */
/* Task 16 落盘:                                                       */
/*   const es = new EventSource('/events/' + case_id)                  */
/*   按 event_type dispatch 到 4 栏 DOM 更新                             */
/* 事件类型契约见 sse/broker.py:                                        */
/*   analyse_done / locate_done / verify_done /                        */
/*   assign_committed / submit_done / audit_appended                   */
/* ------------------------------------------------------------------ */

(function () {
  "use strict";

  // ---- DOM 引用(模板渲染后必须存在) ----
  var $caseId     = document.getElementById("case-id");
  var $colAnalyse = document.getElementById("col_analyse");
  var $colLocate  = document.getElementById("col_locate");
  var $colVerify  = document.getElementById("col_verify");
  var $colAssign  = document.getElementById("col_assign");
  var $auditList  = document.getElementById("audit-list");
  var $toast      = document.getElementById("toast");

  if (!$caseId || !$colAnalyse || !$colLocate || !$colVerify || !$colAssign) {
    console.error("[sse.js] 4 栏 DOM 引用缺失,客户端中止");
    return;
  }

  var caseId = $caseId.textContent || $caseId.getAttribute("data-case-id") || "";
  if (!caseId) {
    console.error("[sse.js] case-id 缺失,客户端中止");
    return;
  }

  // ---- 工具 ----
  function escapeHtml(s) {
    if (s == null) return "";
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showToast(message, kind) {
    if (!$toast) return;
    $toast.className = "toast is-visible " + (kind === "error" ? "is-error" : "is-success");
    $toast.textContent = message;
    setTimeout(function () {
      $toast.className = "toast";
    }, 1800);
  }

  // ---- 4 栏渲染 ----
  function renderAnalyse(data) {
    // data: {case_id, phrases:[{text, section}, ...], dict_version?}
    var html = "";
    var phrases = (data && data.phrases) || [];
    if (!phrases.length) {
      html = '<div class="col__placeholder">暂无候选诊断短语(模型不可达或解析失败)</div>';
    } else {
      html += '<div class="text-muted" style="font-size:11.5px;margin-bottom:6px;">'
            + "抽出 " + phrases.length + " 条短语 · 点选后第 2 栏自动出候选 ICD"
            + "</div>";
      html += '<ul class="cand-list">';
      for (var i = 0; i < phrases.length; i++) {
        var p = phrases[i];
        // phrase-chip 带 data-phrase,供 $colAnalyse click 委托触发 locate
        html += "<li class=\"cand-item\">"
              + "  <span class=\"cand-item__meta\">" + escapeHtml(p.section || "—") + "</span>"
              + "  <span class=\"phrase-chip\" data-phrase=\"" + escapeHtml(p.text) + "\""
              + " data-section=\"" + escapeHtml(p.section || "") + "\">"
              + escapeHtml(p.text) + "</span>"
              + "</li>";
      }
      html += "</ul>";
    }
    $colAnalyse.innerHTML = html;
  }

  function renderLocate(data) {
    // data: {case_id, candidates:[{icd_code, icd_name, chapter?, dict_hash_prefix}, ...]}
    var cands = (data && data.candidates) || [];
    if (!cands.length) {
      $colLocate.innerHTML = '<div class="col__placeholder">暂无候选 ICD(请先点选第 1 栏短语)</div>';
      return;
    }
    var html = "<ul class=\"cand-list\">";
    for (var i = 0; i < cands.length; i++) {
      var c = cands[i];
      var chapter = c.chapter ? " · " + escapeHtml(c.chapter) : "";
      var hash = c.dict_hash_prefix ? " · 字典 " + escapeHtml(c.dict_hash_prefix) : "";
      html += "<li class=\"cand-item\">"
            + "  <span class=\"cand-item__code\">" + escapeHtml(c.icd_code) + "</span>"
            + "  <span class=\"cand-item__name\">" + escapeHtml(c.icd_name) + "</span>"
            + "  <span class=\"cand-item__meta\">" + chapter + hash + "</span>"
            + "</li>";
    }
    html += "</ul>";
    $colLocate.innerHTML = html;
  }

  function renderVerify(data) {
    // data: {case_id, issues:[{rule_id, severity, message, suggestion}, ...]}
    var issues = (data && data.issues) || [];
    if (!issues.length) {
      $colVerify.innerHTML = '<div class="col__placeholder">跨字段核验通过 · 无 issue</div>';
      return;
    }
    var html = "<ul class=\"issue-list\">";
    for (var i = 0; i < issues.length; i++) {
      var it = issues[i];
      var sev = (it.severity || "info").toLowerCase();
      html += "<li class=\"issue-item sev-" + escapeHtml(sev) + "\">"
            + "  <div class=\"issue-item__head\">"
            + "    <span class=\"issue-item__rule\">[" + escapeHtml(it.rule_id || "—") + "]</span>"
            + "    <span class=\"issue-item__msg\">" + escapeHtml(it.message) + "</span>"
            + "  </div>"
            + (it.suggestion
                ? "  <span class=\"issue-item__suggestion\">建议:" + escapeHtml(it.suggestion) + "</span>"
                : "")
            + "</li>";
    }
    html += "</ul>";
    $colVerify.innerHTML = html;
  }

  function renderAudit(data) {
    // data: AuditLogEntry 字段:who / before / after / reason / when_iso / agent_attribution
    if (!$auditList) return;
    var li = document.createElement("li");
    li.className = "audit-item is-just-added";
    li.setAttribute("data-agent", data.agent_attribution || "manual");
    var beforeHtml = data.before
      ? '<span class="audit-item__before">' + escapeHtml(data.before) + '</span>'
      : '<span class="audit-item__before" style="color:var(--text-faint);">∅</span>';
    var arrowHtml = '<span class="audit-item__arrow">→</span>';
    var afterHtml = data.after
      ? '<span class="audit-item__after">' + escapeHtml(data.after) + '</span>'
      : '<span class="audit-item__after" style="color:var(--text-faint);">∅</span>';
    li.innerHTML =
        "<div class=\"audit-item__line1\">"
      + "  <span class=\"audit-item__who\">" + escapeHtml(data.who || "—") + "</span>"
      + "  <span class=\"audit-item__when\">" + escapeHtml(data.when_iso || "") + "</span>"
      + "</div>"
      + "<div class=\"audit-item__line2\">"
      + "  " + beforeHtml + " " + arrowHtml + " " + afterHtml
      + "  · " + escapeHtml(data.reason || "")
      + "</div>";
    $auditList.insertBefore(li, $auditList.firstChild);
    // 800ms 之后摘掉 is-just-added,避免下次追加时动画重播
    setTimeout(function () { li.classList.remove("is-just-added"); }, 850);
  }

  // ---- 6 类事件 dispatch ----
  function dispatch(ev) {
    try {
      switch (ev.type) {
        case "analyse_done":     return renderAnalyse(ev.data || {});
        case "locate_done":      return renderLocate(ev.data || {});
        case "verify_done":      return renderVerify(ev.data || {});
        case "assign_committed": return renderAudit(ev.data || {});
        case "submit_done":
        case "submit_failed":
          showToast(
            (ev.data && ev.data.message) || (ev.type === "submit_done" ? "提交成功" : "提交失败"),
            ev.type === "submit_done" ? "success" : "error"
          );
          return;
        case "audit_appended":   return renderAudit(ev.data || {});
        default:
          console.warn("[sse.js] 未知事件类型:", ev.type);
      }
    } catch (err) {
      console.error("[sse.js] 渲染事件失败:", ev.type, err);
    }
  }

  // ---- 解析 SSE data: <json>\n\n 文本 ----
  function parseSseText(text) {
    // text = "data: {...}\n\n" 或多行累加
    var lines = text.split("\n");
    var dataLine = null;
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i];
      if (line.indexOf("data: ") === 0) {
        dataLine = line.substring(6);
        break;
      }
    }
    if (!dataLine) return null;
    try {
      return JSON.parse(dataLine);
    } catch (e) {
      console.warn("[sse.js] SSE JSON 解析失败:", e, dataLine);
      return null;
    }
  }

  // ---- 启动 EventSource ----
  var url = "/events/" + encodeURIComponent(caseId);
  var es = null;
  try {
    es = new EventSource(url);
  } catch (e) {
    console.error("[sse.js] new EventSource 失败:", e);
    return;
  }

  es.onopen = function () {
    console.log("[sse.js] SSE 已连接:", url);
  };
  es.onerror = function (e) {
    console.warn("[sse.js] SSE 错误/重连中:", e);
  };
  // broker.publish 推过来的是 {"type":..., "data":{...}};浏览器 EventSource
  // 默认不解析 type+data 分段,我们用 onmessage 拿 data 字符串,再 JSON.parse。
  // 服务端"data: {json}\n\n"格式已把 type 字段嵌进 JSON 顶层,故 onmessage 即可。
  es.onmessage = function (e) {
    var ev = parseSseText("data: " + e.data);
    if (ev) dispatch(ev);
  };

  // ---- 页面加载后自动跑完整流水线:analyse → locate → verify ----
  // 首个可用瞬间:第 1~3 栏自动亮起(≤2 秒)。第 4 栏由服务端渲染草稿 + 审计链,
  // 编码员点第 2 栏候选写主诊断后再提交。无病程(HIS 未就绪)时不空跑。
  function autoPipeline() {
    var $note = document.querySelector(".note-section");
    if (!$note) return;  // 无病程 → 不空跑
    var dict = document.getElementById("draft-dict");
    var dictVersion = dict ? (dict.getAttribute("data-dict-version") || "").trim() : "";

    fetch("/api/analyse", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ case_id: caseId })
    })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data && data.phrases) renderAnalyse(data);
        var phrases = (data && data.phrases) || [];
        if (!phrases.length || !dictVersion || dictVersion === "—") return null;
        var texts = phrases.map(function (p) { return p.text; });
        return fetch("/api/locate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ phrases: texts, dict_version: dictVersion })
        }).then(function (r) { return r.json(); });
      })
      .then(function (loc) {
        if (!loc) return null;
        if (loc.candidates) renderLocate(loc);
        return fetch("/api/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ case_id: caseId, candidates: loc.candidates || [] })
        }).then(function (r) { return r.json(); });
      })
      .then(function (ver) { if (ver) renderVerify(ver); })
      .catch(function () { /* SSE 事件兜底;失败不弹窗骚扰 */ });
  }
  if (document.readyState === "complete" || document.readyState === "interactive") {
    autoPipeline();
  } else {
    document.addEventListener("DOMContentLoaded", autoPipeline);
  }

  // ---- 从草稿卡 + 状态栏读当前值,构造病案首页 24 字段提交体 ----
  // 字典版本 / 哈希从状态栏(draft-dict 的 data-*)取,保证「UI 显示 == 落库」
  function readDraft() {
    var dict = document.getElementById("draft-dict");
    var dictVersion = dict ? (dict.getAttribute("data-dict-version") || "").trim() : "";
    var dictHash = dict ? (dict.getAttribute("data-dict-hash") || "").trim() : "";
    var coderEl = document.getElementById("draft-coder-input");
    var admEl = document.getElementById("draft-admitted");
    var disEl = document.getElementById("draft-discharge");
    var primaryEl = document.getElementById("draft-primary");
    var otherEl = document.getElementById("draft-other");
    var opEl = document.getElementById("draft-op");
    // 其他诊断:草稿里可能是 "I25.1 E11.901" 或逗号分隔,统一拆成数组
    var otherRaw = otherEl ? (otherEl.textContent || "").trim() : "";
    var otherDx = otherRaw ? otherRaw.split(/[\s,，、]+/).filter(Boolean) : [];
    return {
      case_id: caseId,
      dict_version: dictVersion,
      dict_hash_prefix: dictHash,
      primary_dx: primaryEl ? (primaryEl.getAttribute("data-icd") || primaryEl.textContent || "").trim() : "",
      other_dx: otherDx,
      primary_op: opEl ? (opEl.getAttribute("data-icd") || opEl.textContent || "").trim() : "",
      admitted_condition: admEl ? admEl.value : "不明",
      discharge_mode: disEl ? disEl.value : "医嘱离院",
      coder_id: coderEl ? (coderEl.value || "").trim() : "coder_001"
    };
  }

  // ---- submit 按钮:POST /api/submit + toast + 2 秒后切下一份病案 ----
  var $submit = document.getElementById("submit-btn");
  if ($submit) {
    $submit.addEventListener("click", function () {
      var draft = readDraft();
      if (!draft.primary_dx) {
        showToast("请先在第 4 栏选定主诊断再提交", "error");
        return;
      }
      $submit.disabled = true;
      fetch("/api/submit", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(draft)
      })
        .then(function (resp) {
          showToast("提交 HTTP " + resp.status, resp.ok ? "success" : "error");
          if (resp.ok) {
            var status = document.getElementById("submit-status");
            if (status) {
              status.textContent = "已提交 · HTTP " + resp.status +
                " · " + draft.dict_version;
              status.className = "submit-status is-ok";
            }
            // 2 秒后切到下一份病案
            setTimeout(function () {
              var next = nextCaseId(caseId);
              if (next) window.location.href = "/cases/" + encodeURIComponent(next);
              else window.location.reload();
            }, 2000);
          } else {
            $submit.disabled = false;
          }
        })
        .catch(function (err) {
          showToast("提交失败:" + (err && err.message ? err.message : err), "error");
          $submit.disabled = false;
        });
    });
  }

  // ---- 回滚按钮:POST /api/rollback → 把主诊断改回最后模型草稿 ----
  var $rollback = document.getElementById("rollback-btn");
  if ($rollback) {
    $rollback.addEventListener("click", function () {
      var coderEl = document.getElementById("draft-coder-input");
      var who = coderEl ? (coderEl.value || "coder_001") : "coder_001";
      $rollback.disabled = true;
      fetch("/api/rollback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ case_id: caseId, who: who })
      })
        .then(function (resp) {
          if (resp.status === 409) {
            showToast("无模型草稿可回滚", "error");
            $rollback.disabled = false;
            return null;
          }
          return resp.json().then(function (data) { return { resp: resp, data: data }; });
        })
        .then(function (r) {
          if (!r) return;
          if (!r.resp.ok) {
            showToast("回滚失败 HTTP " + r.resp.status, "error");
            $rollback.disabled = false;
            return;
          }
          var after = (r.data.entry && r.data.entry.after) || "";
          // 第 4 栏主诊断刷回模型草稿值 + 红字闪一下(复用改码动画)
          var primaryEl = document.getElementById("draft-primary");
          if (primaryEl) {
            primaryEl.textContent = after;
            primaryEl.setAttribute("data-icd", after);
            var card = document.getElementById("draft-card");
            if (card) {
              card.classList.remove("is-edited");
              // 强制重排以重播动画
              void card.offsetWidth;
              card.classList.add("is-edited");
            }
          }
          showToast("已回滚到最后模型草稿", "success");
          $rollback.disabled = false;
        })
        .catch(function (err) {
          showToast("回滚失败:" + (err && err.message ? err.message : err), "error");
          $rollback.disabled = false;
        });
    });
  }

  // ---- 第 1 栏短语点击 → 触发 locate;第 2 栏候选点击 → 写进第 4 栏主诊断 ----
  if ($colAnalyse) {
    $colAnalyse.addEventListener("click", function (e) {
      var chip = e.target.closest ? e.target.closest(".phrase-chip") : null;
      if (!chip) return;
      var phrase = chip.getAttribute("data-phrase") || chip.textContent.trim();
      var dict = document.getElementById("draft-dict");
      var dictVersion = dict ? (dict.getAttribute("data-dict-version") || "").trim() : "";
      if (!dictVersion || dictVersion === "—") {
        showToast("字典未就绪,无法定位 ICD", "error");
        return;
      }
      fetch("/api/locate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ phrases: [phrase], dict_version: dictVersion })
      })
        .then(function (r) { return r.json(); })
        .then(function (data) { renderLocate(data); })
        .catch(function () { showToast("字典定位失败", "error"); });
    });
  }

  if ($colLocate) {
    $colLocate.addEventListener("click", function (e) {
      var item = e.target.closest ? e.target.closest(".cand-item") : null;
      if (!item) return;
      var codeEl = item.querySelector(".cand-item__code");
      var code = codeEl ? codeEl.textContent.trim() : "";
      if (!code) return;
      // 采纳到第 4 栏主诊断(data-icd 供 submit 读取真实编码)
      var primaryEl = document.getElementById("draft-primary");
      if (primaryEl) {
        primaryEl.textContent = code;
        primaryEl.setAttribute("data-icd", code);
      }
      var card = document.getElementById("draft-card");
      if (card) { card.classList.remove("is-edited"); void card.offsetWidth; card.classList.add("is-edited"); }
      showToast("已选定主诊断 " + code + "(提交前可改)", "success");
    });
  }

  // ---- 下一份病案号:C001 → C002 → ... → C050 → null ----
  function nextCaseId(cur) {
    var m = /^C(\d{3})$/.exec(cur || "");
    if (!m) return null;
    var n = parseInt(m[1], 10);
    if (n >= 50) return null;
    return "C" + String(n + 1).padStart(3, "0");
  }
})();
