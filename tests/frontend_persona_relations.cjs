// The persona editor's 特别关系 field: one person a line ("QQ号 关系 说明"), shown back the same way.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const app = fs.readFileSync(path.join(__dirname, '../shiori/static/app.js'), 'utf8').split('\r\n').join('\n');
const start = app.indexOf('function parseRelations');
const end = app.indexOf('\n}\n', start) + 2;
assert.ok(start >= 0, 'parseRelations is defined');
const parseRelations = new Function(app.slice(start, end) + '\nreturn parseRelations;')();
assert.deepStrictEqual(parseRelations('12345678 爸爸 很疼你，但管得严\n 87654321，男朋友\n\n'), [
  {account_id: '12345678', relation: '爸爸', note: '很疼你，但管得严'},
  {account_id: '87654321', relation: '男朋友'}]);
assert.deepStrictEqual(parseRelations(''), []);
assert.deepStrictEqual(parseRelations('只有一个词'), [{account_id: '只有一个词', relation: ''}]);   // the server says what is missing
assert.match(app, /kind === "persona" && data\.relations_text !== undefined\) \{ payload\.relations = parseRelations\(data\.relations_text\); delete payload\.relations_text; \}/);

const page = fs.readFileSync(path.join(__dirname, '../shiori/static/personas-page.js'), 'utf8').split('\r\n').join('\n');
const ctx = {textarea: (name, title, value, hint) => `<textarea name="${name}" title="${title}">${value}</textarea><small>${hint}</small>`};
vm.createContext(ctx);
vm.runInContext(page.slice(page.indexOf('function relationsField'), page.indexOf('function chatPromptField')), ctx);
const html = vm.runInContext('relationsField({relations:[{account_id:"12345678",relation:"爸爸",note:"很疼你"},{account_id:"87654321",relation:"男朋友"}]})', ctx);
assert.match(html, /name="relations_text" title="特别关系">12345678 爸爸 很疼你\n87654321 男朋友</);
assert.match(html, /只按 QQ 号认人/);
assert.match(vm.runInContext('relationsField(null)', ctx), /name="relations_text" title="特别关系"><\/textarea>/);
assert.match(page, /\$\{chatPromptField\("private_prompt","私聊提示词","private",item\)\}\$\{relationsField\(item\)\}/);
console.log('PASS: persona relations field');
