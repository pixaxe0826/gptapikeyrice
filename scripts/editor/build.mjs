import {build} from "esbuild";
import {createHash} from "node:crypto";
import {existsSync, readFileSync, writeFileSync} from "node:fs";
import {resolve, dirname} from "node:path";
import {fileURLToPath} from "node:url";
import {gzipSync} from "node:zlib";

const root = dirname(fileURLToPath(import.meta.url));
const vendor = resolve(root, "../../static/vendor");
const lock = JSON.parse(readFileSync(resolve(root, "package-lock.json"), "utf8"));
const bundles = [
  {name: "codemirror", entry: "editor.mjs"},
  {name: "prettier", entry: "prettier.mjs"},
];
const manifestPath = resolve(vendor,"versions.json");
const previous = readFileSync(manifestPath,"utf8");
const newline = previous.includes("\r\n")?"\r\n":"\n";
const outputs = new Set(bundles.map(({name})=>name+".js"));
const manifest = JSON.parse(previous).filter(entry=>!outputs.has(entry.bundle));

for (const {name, entry} of bundles) {
  const filename = name+".js";
  const result = await build({
    absWorkingDir: root, entryPoints: [entry], outfile: resolve(vendor, filename),
    bundle: true, minify: true, format: "esm", target: "es2022", metafile: true, write: false,
    legalComments: "none", charset: "utf8",
  });
  const inputs = Object.values(result.metafile.outputs)[0].inputs;
  const paths = [...new Set(Object.entries(inputs).filter(([, value]) => value.bytesInOutput)
    .map(([file]) => file.match(/^(node_modules\/(?:@[^/]+\/)?[^/]+)\//)?.[1]).filter(Boolean))].sort();
  const entries = [], licenses = [];
  for (const dir of paths) {
    const {version, resolved:tarball, integrity, license} = lock.packages[dir];
    const dependency = dir.slice("node_modules/".length);
    const file = ["LICENSE","LICENSE.md","LICENSE.txt","LICENSE-MIT"].find(name=>existsSync(resolve(root,dir,name)));
    if (!tarball || !integrity || !file) throw Error("Missing provenance for " + dependency);
    entries.push({name:dependency,version,tarball,integrity,license,bundle:filename});
    licenses.push(dependency+" "+version+" ("+license+")\n\n"+readFileSync(resolve(root,dir,file),"utf8").trim());
  }
  const [bundle] = result.outputFiles;
  manifest.push({
    name:"gpt-local-"+name, version:lock.version, bundle:filename,
    integrity:"sha512-"+createHash("sha512").update(bundle.contents).digest("base64"),
  }, ...entries);
  writeFileSync(resolve(vendor,filename),bundle.contents);
  writeFileSync(resolve(vendor,name+".LICENSES.txt"),licenses.join("\n\n"+"-".repeat(72)+"\n\n")+"\n");
  console.log(filename+": "+bundle.contents.length+" bytes, "+gzipSync(bundle.contents,{level:9}).length+
    " gzipped bytes, "+entries.length+" runtime packages");
}
writeFileSync(manifestPath,(JSON.stringify(manifest,null,2)+"\n").replaceAll("\n",newline));
