import {format} from "prettier/standalone";
import babel from "prettier/plugins/babel";
import estree from "prettier/plugins/estree";
import typescript from "prettier/plugins/typescript";
import html from "prettier/plugins/html";
import postcss from "prettier/plugins/postcss";
import markdown from "prettier/plugins/markdown";
import yaml from "prettier/plugins/yaml";
import {createTwoFilesPatch, OMIT_HEADERS} from "diff";

const plugins = [babel, estree, typescript, html, postcss, markdown, yaml];
const encoder = new TextEncoder();
const byteLimit = 128_000;

export async function formatEditor(text, parser, path) {
  if (encoder.encode(text).length > byteLimit)
    throw new Error("편집기 분석 한도는 128 KB입니다.");
  let content;
  try {
    content = await format(text, {parser, plugins, endOfLine: "lf"});
  } catch {
    throw new Error("정리 도구가 파일을 처리하지 못했습니다. 문법을 확인하세요.");
  }
  if (encoder.encode(content).length > byteLimit)
    throw new Error("정리 결과가 편집기 분석 한도를 초과했습니다.");
  if (content === text) return {formatter: "prettier", content, diff: ""};
  const patch = createTwoFilesPatch("", "", text, content, "", "",
    {context: 3, timeout: 1000, maxEditLength: 4000, headerOptions: OMIT_HEADERS});
  if (patch === undefined)
    throw new Error("차이가 너무 커 미리보기를 만들 수 없습니다. 변경 범위를 줄이세요.");
  const displayPath = path.replace(/[\r\n]/g," ");
  return {formatter: "prettier", content,
    diff: ("--- 원본/"+displayPath+"\n+++ 편집기/"+displayPath+"\n"+patch).slice(0, 200_000)};
}
