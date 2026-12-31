/* Interactive multiple-choice user clarification card (ask_user_question). */
"use strict";
(() => {
  const api = window.GPTAgent?.api;
  const resolvedMap = new Map(); // questionId -> { status, answers }

  function renderCard(questionItem, { onResolved } = {}) {
    const card = document.createElement("section");
    card.className = "agent-question-card";
    card.dataset.questionId = questionItem.id;
    card.setAttribute("aria-label", "에이전트 확인 질문");

    const head = document.createElement("div");
    head.className = "agent-question-head";
    const title = document.createElement("strong");
    title.textContent = questionItem.title || "확인이 필요한 사항";
    const badge = document.createElement("span");
    badge.className = "agent-question-badge";
    badge.textContent = "선택 필요";
    head.append(title, badge);
    card.append(head);

    const existing = resolvedMap.get(questionItem.id);
    if (existing) {
      badge.textContent = existing.status === "dismissed" ? "기본안으로 진행" : "답변 완료";
      const summary = document.createElement("p");
      summary.className = "agent-question-done";
      if (existing.status === "dismissed") {
        summary.textContent = "질문을 건너뛰고 추천 기본안으로 진행하도록 전달했습니다.";
      } else {
        summary.textContent = (existing.answers || []).map((a) => {
          const vals = [...(a.selected || []), ...(a.other ? [`기타: ${a.other}`] : [])].join(", ");
          return `• ${a.question} → ${vals}`;
        }).join(" / ");
      }
      card.append(summary);
      return card;
    }

    const selections = new Map(); // qid -> Set(option)
    const others = new Map(); // qid -> string

    for (const [idx, q] of (questionItem.questions || []).entries()) {
      const selSet = new Set();
      selections.set(q.id, selSet);
      others.set(q.id, "");

      const block = document.createElement("div");
      block.className = "agent-question-item";

      const prompt = document.createElement("p");
      prompt.className = "agent-question-prompt";
      prompt.textContent = `${idx + 1}. ${q.question}`;
      if (q.is_multi_select) {
        const hint = document.createElement("span");
        hint.className = "agent-question-hint";
        hint.textContent = "(복수 선택 가능)";
        prompt.append(hint);
      }
      block.append(prompt);

      const optsWrap = document.createElement("div");
      optsWrap.className = "agent-question-options";
      const buttons = [];
      for (const opt of q.options || []) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "agent-question-opt";
        btn.textContent = opt;
        btn.setAttribute("aria-pressed", "false");
        btn.addEventListener("click", () => {
          if (q.is_multi_select) {
            if (selSet.has(opt)) selSet.delete(opt);
            else selSet.add(opt);
          } else {
            selSet.clear();
            selSet.add(opt);
          }
          for (const b of buttons) {
            b.setAttribute("aria-pressed", String(selSet.has(b.textContent)));
          }
          syncSubmit();
        });
        buttons.push(btn);
        optsWrap.append(btn);
      }
      block.append(optsWrap);

      if (q.allow_other !== false) {
        const input = document.createElement("input");
        input.type = "text";
        input.className = "agent-question-other";
        input.placeholder = "기타 의견 직접 입력 (선택)…";
        input.maxLength = 2000;
        input.addEventListener("input", () => {
          others.set(q.id, input.value.trim());
          syncSubmit();
        });
        block.append(input);
      }
      card.append(block);
    }

    const actions = document.createElement("div");
    actions.className = "setting-actions";
    const submitBtn = document.createElement("button");
    submitBtn.type = "button";
    submitBtn.className = "primary-button";
    submitBtn.textContent = "답변 제출";
    submitBtn.disabled = true;

    const skipBtn = document.createElement("button");
    skipBtn.type = "button";
    skipBtn.textContent = "추천안으로 자동 진행";

    const statusEl = document.createElement("p");
    statusEl.className = "setting-status";
    statusEl.role = "status";

    function syncSubmit() {
      const ready = (questionItem.questions || []).every((q) => {
        const set = selections.get(q.id);
        return (set && set.size > 0) || !!(others.get(q.id) || "").trim();
      });
      submitBtn.disabled = !ready;
    }

    async function send(dismissed) {
      submitBtn.disabled = true;
      skipBtn.disabled = true;
      statusEl.textContent = "답변 전송 중…";
      statusEl.dataset.error = "false";
      try {
        const answers = dismissed ? [] : (questionItem.questions || []).map((q) => ({
          id: q.id,
          selected: [...(selections.get(q.id) || [])],
          other: others.get(q.id) || "",
        }));
        const result = await api("/api/questions/" + encodeURIComponent(questionItem.id), {
          dismissed,
          answers,
        });
        resolvedMap.set(questionItem.id, { status: result.status, answers: result.answers });
        onResolved?.(questionItem.id, result);
      } catch (err) {
        statusEl.textContent = err.message || "답변 전송에 실패했습니다.";
        statusEl.dataset.error = "true";
        skipBtn.disabled = false;
        syncSubmit();
      }
    }

    submitBtn.addEventListener("click", () => send(false));
    skipBtn.addEventListener("click", () => send(true));
    actions.append(submitBtn, skipBtn);
    card.append(actions, statusEl);
    return card;
  }

  function markResolved(id, data) {
    if (!id) return;
    resolvedMap.set(id, { status: data?.status || "answered", answers: data?.answers || [] });
  }

  window.GPTQuestions = { renderCard, markResolved };
})();
