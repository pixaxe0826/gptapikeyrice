import {build} from "esbuild";
import {createHash} from "node:crypto";
import {existsSync, readFileSync, writeFileSync} from "node:fs";
import {resolve, dirname} from "node:path";
import {fileURLToPath} from "node:url";

const root = dirname(fileURLToPath(import.meta.url));
const vendor = resolve(root, "../../static/vendor");
const lock = JSON.parse(readFileSync(resolve(root, "package-lock.json"), "utf8"));
const filename = "codemirror.js";
const result = await build({
  absWorkingDir: root, entryPoints: ["editor.mjs"], outfile: resolve(vendor, filename),
  bundle: true, minify: true, format: "esm", target: "es2022", metafile: true, write: false,
  legalComments: "none", charset: "utf8",
});
const inputs = Object.values(result.metafile.outputs)[0].inputs;
const paths = [...new Set(Object.entries(inputs).filter(([, value]) => value.bytesInOutput)
  .map(([file]) => file.match(/^(node_modules\/(?:@[^/]+\/)?[^/]+)\//)?.[1]).filter(Boolean))].sort();
const entries = [], licenses = [];
for (const dir of paths) {
  const {version, resolved:tarball, integrity, license} = lock.packages[dir];
  const name = dir.slice("node_modules/".length);
  const file = ["LICENSE","LICENSE.md","LICENSE.txt","LICENSE-MIT"].find(name=>existsSync(resolve(root,dir,name)));
  if (!tarball || !integrity || !file) throw Error("Missing provenance for " + name);
  entries.push({name,version,tarball,integrity,license,bundle:filename});
  licenses.push(name+" "+version+" ("+license+")\n\n"+readFileSync(resolve(root,dir,file),"utf8").trim());
}
const [bundle] = result.outputFiles;
const manifestPath = resolve(vendor,"versions.json");
const previous = readFileSync(manifestPath,"utf8");
const newline = previous.includes("\r\n")?"\r\n":"\n";
const manifest = JSON.parse(previous).filter(entry=>entry.bundle!==filename);
manifest.push({
  name:"gpt-local-codemirror", version:lock.version, bundle:filename,
  integrity:"sha512-"+createHash("sha512").update(bundle.contents).digest("base64"),
}, ...entries);
writeFileSync(resolve(vendor,filename),bundle.contents);
writeFileSync(resolve(vendor,"codemirror.LICENSES.txt"),licenses.join("\n\n"+"-".repeat(72)+"\n\n")+"\n");
writeFileSync(manifestPath,(JSON.stringify(manifest,null,2)+"\n").replaceAll("\n",newline));
console.log(filename+": "+bundle.contents.length+" bytes, "+entries.length+" runtime packages");
