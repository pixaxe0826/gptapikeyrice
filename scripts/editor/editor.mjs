import {EditorState} from "@codemirror/state";
import {EditorView, highlightActiveLine, highlightActiveLineGutter, keymap, lineNumbers} from "@codemirror/view";
import {defaultKeymap, history, historyKeymap} from "@codemirror/commands";
import {bracketMatching, foldGutter, foldKeymap, HighlightStyle, indentOnInput, StreamLanguage, syntaxHighlighting} from "@codemirror/language";
import {closeBrackets, closeBracketsKeymap} from "@codemirror/autocomplete";
import {lintGutter, lintKeymap, setDiagnostics} from "@codemirror/lint";
import {openSearchPanel, search, searchKeymap} from "@codemirror/search";
import {python} from "@codemirror/lang-python";
import {javascript} from "@codemirror/lang-javascript";
import {json} from "@codemirror/lang-json";
import {html} from "@codemirror/lang-html";
import {css} from "@codemirror/lang-css";
import {markdown} from "@codemirror/lang-markdown";
import {yaml} from "@codemirror/lang-yaml";
import {cpp} from "@codemirror/lang-cpp";
import {rust} from "@codemirror/lang-rust";
import {shell} from "@codemirror/legacy-modes/mode/shell";
import {go} from "@codemirror/legacy-modes/mode/go";
import {tags} from "@lezer/highlight";

const languages = [
  [/.(py|pyi|pyw)$/i,"Python",python],
  [/.(ts|mts|cts)$/i,"TypeScript",()=>javascript({typescript:true})],
  [/.tsx$/i,"TypeScript + JSX",()=>javascript({typescript:true,jsx:true})],
  [/.jsx$/i,"JavaScript + JSX",()=>javascript({jsx:true})],
  [/.(js|mjs|cjs)$/i,"JavaScript",javascript],
  [/.json$/i,"JSON",json],
  [/.(htm|html)$/i,"HTML",html],
  [/.css$/i,"CSS",css],
  [/.(md|markdown)$/i,"Markdown",markdown],
  [/.(yaml|yml)$/i,"YAML",yaml],
  [/.(sh|bash|ksh|dash|zsh)$/i,"Shell",()=>StreamLanguage.define(shell)],
  [/.(c|h|cpp|cc|cxx|hpp|hh)$/i,"C / C++",cpp],
  [/.rs$/i,"Rust",rust],
  [/.go$/i,"Go",()=>StreamLanguage.define(go)],
];
const highlight = HighlightStyle.define([
  {tag: [tags.keyword,tags.operatorKeyword,tags.modifier,tags.definitionKeyword], class: "gpt-cm-keyword"},
  {tag: [tags.string,tags.special(tags.string),tags.regexp], class: "gpt-cm-string"},
  {tag: [tags.number,tags.bool,tags.null,tags.atom], class: "gpt-cm-number"},
  {tag: [tags.comment,tags.lineComment,tags.blockComment,tags.quote], class: "gpt-cm-comment"},
  {tag: [tags.definition(tags.variableName),tags.function(tags.variableName),tags.tagName,tags.heading], class: "gpt-cm-definition"},
  {tag: [tags.propertyName,tags.attributeName,tags.typeName,tags.className,tags.namespace], class: "gpt-cm-type"},
  {tag: [tags.operator,tags.punctuation], class: "gpt-cm-punctuation"},
  {tag: tags.strong, fontWeight:"bold"},
  {tag: tags.emphasis, fontStyle:"italic"},
  {tag: tags.link, textDecoration:"underline"},
]);
const phrases = EditorState.phrases.of({
  "Find":"찾기", "Replace":"바꾸기", "next":"다음", "previous":"이전", "all":"모두 선택",
  "match case":"대소문자", "regexp":"정규식", "by word":"단어 단위", "replace":"바꾸기",
  "replace all":"모두 바꾸기", "close":"닫기", "Control character":"제어 문자",
  "Fold line":"줄 접기", "Unfold line":"줄 펼치기",
});

export function mount({parent, path, content, readOnly, onChange, save}) {
  const [, language, parser] = languages.find(([pattern]) => pattern.test(path)) || [null,"일반 텍스트",null];
  const view = new EditorView({parent, doc:content, extensions:[
    EditorState.readOnly.of(readOnly), EditorView.editable.of(!readOnly), parser ? parser() : [], phrases,
    lineNumbers(), highlightActiveLineGutter(), highlightActiveLine(), foldGutter(),
    history(), indentOnInput(), bracketMatching(), closeBrackets(), lintGutter(), search({top:true}),
    syntaxHighlighting(highlight), EditorView.lineWrapping,
    EditorView.contentAttributes.of({"aria-label":"파일 편집기", "spellcheck":"false"}),
    keymap.of([{key:"Mod-s",run:()=>{save();return true;},preventDefault:true},
      ...closeBracketsKeymap, ...searchKeymap, ...historyKeymap, ...foldKeymap, ...lintKeymap, ...defaultKeymap]),
    EditorView.updateListener.of(update => {if (update.docChanged) onChange(update.state.doc.toString());}),
  ]});
  function position(row, column) {
    const line = view.state.doc.line(Math.max(1,Math.min(row,view.state.doc.lines)));
    return line.from + [...line.text].slice(0,Math.max(0,column-1)).join("").length;
  }
  return {
    language,
    content:()=>view.state.doc.toString(),
    destroy:()=>view.destroy(),
    focus:()=>view.focus(),
    search:()=>{openSearchPanel(view);},
    replace:text=>view.dispatch({changes:{from:0,to:view.state.doc.length,insert:text}}),
    diagnostics:items=>view.dispatch(setDiagnostics(view.state,items.map(item=>{
      const from=position(item.line,item.column), line=view.state.doc.lineAt(from);
      return {from,to:Math.min(line.to,from+1),severity:item.severity,message:item.message,source:item.checker};
    }))),
    jump:(line,column)=>{
      view.dispatch({selection:{anchor:position(line,column)},scrollIntoView:true});
      view.focus();
    },
  };
}
