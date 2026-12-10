"use strict";
(() => {
  const reference = /^\/api\/evidence\/(ev_[a-f0-9]{24})(?:#q-([a-f0-9]{16}))?$/i;
  const toolId = "(?:ev_[a-f0-9]{24}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})";
  const named = new RegExp("\\b(?:command_id|change_id|evidence_id|artifact_id|run_id)\\s*[=:]\\s*`?" + toolId + "`?", "gi");
  const rawId = new RegExp("(?:[ \\t]+·[ \\t]+)?\\b" + toolId + "\\b", "gi");
  function clean(text) { return text.replace(named, "").replace(rawId, ""); }

  function numberFor(numbers, href) {
    if (!numbers.has(href)) numbers.set(href, numbers.size + 1);
    return numbers.get(href);
  }

  function copy(text) {
    const numbers = new Map();
    const internalLink = /\[((?:\\.|[^\]\\])*)\]\((\/(?:api\/[^\s)]+|\?chat_id=[^\s)]+))\)/gi;
    return clean(text.replace(internalLink, (whole, label, href) => {
      if (reference.test(href)) return "[" + numberFor(numbers, href) + "]";
      return new RegExp(toolId, "i").test(href) ? label : whole;
    }));
  }

  function cleanRendered(target) {
    const walker = document.createTreeWalker(target, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        return node.parentElement.closest("pre") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
      },
    });
    while (walker.nextNode()) walker.currentNode.nodeValue = clean(walker.currentNode.nodeValue);
  }

  window.GPTEvidenceDisplay = {reference, numberFor, copy, clean, cleanRendered};
})();
