"use strict";
// Finds the `${…}` parts of HTML template literals in the Studio scripts that could
// put unescaped text in the page. There is no build step, so this reads the source
// directly. An expression passes when it is escaped with escapeHtml, is a constant or
// a count, or only combines markup that passes by the same rules.
const REGEX_BEFORE=/(?:^|[=(,:[!&|?{};+\-*%<>~^\n]|=>|\b(?:return|typeof|case|in|of|delete|void|throw|new|else|do|await|yield))$/;
function skipString(source,at){const quote=source[at++];while(at<source.length&&source[at]!==quote)at+=source[at]==="\\"?2:1;return at+1;}
function skipRegex(source,at){at++;let set=false;while(at<source.length){const c=source[at];if(c==="\\"){at+=2;continue;}if(c==="[")set=true;else if(c==="]")set=false;else if(c==="/"&&!set)break;at++;}at++;while(/[a-z]/i.test(source[at]||""))at++;return at;}
// Returns the index after a literal, comment or template starting at `at`, or `at` when there is none.
function skip(source,at,found){
  const c=source[at];
  if(c==='"'||c==="'")return skipString(source,at);
  if(c==="`")return template(source,at,found);
  if(c==="/"&&source[at+1]==="/"){const end=source.indexOf("\n",at);return end<0?source.length:end;}
  if(c==="/"&&source[at+1]==="*")return source.indexOf("*/",at)+2;
  if(c==="/"&&REGEX_BEFORE.test(source.slice(Math.max(0,at-40),at).trimEnd()))return skipRegex(source,at);
  return at;
}
function template(source,at,found){
  const start=at++,parts=[];let text="";
  while(at<source.length&&source[at]!=="`"){
    if(source[at]==="\\"){text+=source.slice(at,at+2);at+=2;continue;}
    if(source[at]==="$"&&source[at+1]==="{"){
      const from=at+2;at=from;let depth=1;
      while(depth){const next=skip(source,at,found);if(next!==at){at=next;continue;}if(source[at]==="{")depth++;else if(source[at]==="}")depth--;at++;if(at>source.length)throw new Error("Unclosed template at "+start);}
      parts.push({code:source.slice(from,at-1),at:from,before:text});text+="\0";continue;
    }
    text+=source[at++];
  }
  if(found)found.push({start,end:at+1,text,parts});
  return at+1;
}
function templates(source){const found=[];for(let at=0;at<source.length;){const next=skip(source,at,found);at=next===at?at+1:next;}return found;}
// Splits on operators outside brackets, strings and templates.
function split(code,operators){
  const parts=[];let depth=0,from=0;
  for(let at=0;at<code.length;){
    const next=skip(code,at);if(next!==at){at=next;continue;}
    const c=code[at];if("([{".includes(c))depth++;else if(")]}".includes(c))depth--;
    const operator=!depth&&operators.find(value=>code.startsWith(value,at));
    if(operator){parts.push(code.slice(from,at),operator);at+=operator.length;from=at;continue;}
    at++;
  }
  parts.push(code.slice(from));return parts;
}
function closes(code,open){let depth=0;for(let at=open;at<code.length;){const next=skip(code,at);if(next!==at){at=next;continue;}if("([{".includes(code[at]))depth++;else if(")]}".includes(code[at])&&!--depth)return at;at++;}return -1;}
function ternary(code){
  let depth=0,question=-1,nested=0;
  for(let at=0;at<code.length;){
    const next=skip(code,at);if(next!==at){at=next;continue;}
    const c=code[at];if("([{".includes(c))depth++;else if(")]}".includes(c))depth--;
    else if(!depth&&c==="?"&&code[at+1]!=="."&&code[at+1]!=="?"&&code[at-1]!=="?"){if(question<0)question=at;else nested++;}
    else if(!depth&&c===":"&&question>=0){if(nested)nested--;else return [code.slice(question+1,at),code.slice(at+1)];}
    at++;
  }
  return null;
}
function safe(code,builders){
  code=code.trim().replace(/^await\s+/,"");
  while(code[0]==="("&&closes(code,0)===code.length-1)code=code.slice(1,-1).trim();
  if(!code||/^(?:-?[\d.]+|true|false|null|undefined)$/.test(code))return true;
  const branches=ternary(code);if(branches)return branches.every(part=>safe(part,builders));
  for(const operators of [["||","??"],["&&"],["+"]]){
    const parts=split(code,operators).filter((_,index)=>index%2===0);
    if(parts.length>1)return (operators[0]==="&&"?parts.slice(-1):parts).every(part=>safe(part,builders));
  }
  if(/^["']/.test(code)&&skipString(code,0)===code.length)return true;
  if(code[0]==="`"&&template(code,0)===code.length){const found=[];template(code,0,found);return found.at(-1).parts.every(part=>safe(part.code,builders));}
  if(/^[\w$]+$/.test(code))return builders.has("="+code);
  const call=/^(?:window\.)?([\w$]+)\(/.exec(code);
  if(call&&closes(code,call[0].length-1)===code.length-1&&(call[1]==="escapeHtml"||["Number","encodeURIComponent","parseInt"].includes(call[1])||builders.has(call[1])))return true;
  if(/^Math\.\w+\(/.test(code)&&closes(code,code.indexOf("("))===code.length-1)return true;
  if(/\.(?:length|size)$/.test(code)&&!/[<`]/.test(code))return true;
  if(/\.toFixed\(\d*\)$/.test(code))return true;
  if(/^Number\(/.test(code)&&/\)\.toLocaleString\(\)$/.test(code)&&closes(code,6)===code.length-".toLocaleString()".length-1)return true;
  const joined=/\s*\.join\((?:"[^"]*"|'[^']*')\)$/.exec(code);
  return joined?safe(code.slice(0,joined.index),builders):safeList(code,builders);
}
// A list whose every item is safe: an array literal, or the result of a safe callback.
function safeList(code,builders){
  if(code[0]==="["&&closes(code,0)===code.length-1)return split(code.slice(1,-1),[","]).filter((_,index)=>index%2===0).every(part=>safe(part,builders));
  let depth=0,open=-1;
  for(let at=0;at<code.length;){
    const next=skip(code,at);if(next!==at){at=next;continue;}
    if(!depth&&code.startsWith(".map(",at))open=at+4;
    if("([{".includes(code[at]))depth++;else if(")]}".includes(code[at]))depth--;
    at++;
  }
  if(open<0&&code.startsWith("Array.from("))open=10;
  if(open<0||closes(code,open)!==code.length-1)return false;
  const callback=split(code.slice(open+1,-1).trim().replace(/,$/,""),open===10?[","]:["\0"]).at(-1).trim(),arrow=split(callback,["=>"]);
  if(arrow.length===1)return callback==="escapeHtml"||builders.has(callback);
  const body=callback.slice(arrow[0].length+2).trim();
  return (body[0]==="{"?[...returns(body)]:[body]).every(value=>safe(value,builders));
}
function* returns(body){for(let at=0;at<body.length;){const next=skip(body,at);if(next!==at){at=next;continue;}if(/^return\b/.test(body.slice(at,at+7))&&!/[\w$.]/.test(body[at-1]||"")){let depth=0,to=at+6;while(to<body.length){const after=skip(body,to);if(after!==to){to=after;continue;}if("([{".includes(body[to]))depth++;else if(")]}".includes(body[to])){if(!depth)break;depth--;}else if(body[to]===";"&&!depth)break;to++;}yield body.slice(at+6,to);at=to;continue;}at++;}}
function unescaped(source,builders=new Set()){
  const flagged=[];
  for(const item of templates(source))if(/<\/?[a-z]/i.test(item.text))for(const part of item.parts)if(!safe(part.code,builders))flagged.push({at:part.at,to:part.at+part.code.length,line:source.slice(0,part.at).split("\n").length,code:part.code.trim(),before:part.before.slice(-40)});
  // An outer expression is unsafe only because of what it contains; report the inner one.
  return flagged.filter(item=>!flagged.some(other=>other!==item&&other.at>=item.at&&other.to<=item.to));
}
// The expression from `at` up to the end of its statement or declaration.
function expression(source,at){let depth=0,to=at;while(to<source.length){const next=skip(source,to);if(next!==to){to=next;continue;}const c=source[to];if("([{".includes(c))depth++;else if(")]}".includes(c)){if(!depth)break;depth--;}else if(!depth&&(c===";"||c===","))break;to++;}return source.slice(at,to);}
function code(source){let out="";for(let at=0;at<source.length;){const next=skip(source,at);if(next!==at){out+=source.slice(at,next).replace(/[^\n]/g," ");at=next;}else out+=source[at++];}return out;}
// Functions and variables of a script, with every expression each can produce.
function definitions(source){
  const blank=code(source),functions=new Map(),variables=new Map(),add=(map,name,values)=>map.set(name,[...(map.get(name)||[]),...values]);
  for(const match of blank.matchAll(/\bfunction ([\w$]+)\(/g)){
    const open=match.index+match[0].length-1,close=closes(source,open),brace=source.indexOf("{",close);
    add(functions,match[1],[...returns(source.slice(brace+1,closes(source,brace)))]);
  }
  for(const match of blank.matchAll(/(?<![\w$.])([\w$]+)\s*\+?=(?![=>])\s*/g)){
    const value=expression(source,match.index+match[0].length),arrow=split(value,["=>"]);
    if(arrow.length>1){const body=value.slice(arrow[0].length+2).trim();add(functions,match[1],body[0]==="{"?[...returns(body.slice(1,-1))]:[body]);}
    else add(variables,match[1],[value]);
  }
  return {functions,variables};
}
// Names are trusted until one of their expressions is not; removing one can expose others.
function trusted(sources,reviewed=[]){
  const names=new Map(),shared=new Set(reviewed),defs=new Map([...sources].map(([file,source])=>[file,definitions(source)]));
  for(const {functions} of defs.values())for(const [name,values] of functions)if(values.length)shared.add(name);
  for(const [file,{variables}] of defs)names.set(file,new Set([...variables.keys()].map(name=>"="+name)));
  const known=file=>({has:name=>shared.has(name)||names.get(file).has(name)});
  for(let changed=true;changed;){
    changed=false;
    for(const [file,{functions,variables}] of defs){
      for(const [name,values] of functions)if(shared.has(name)&&!reviewed.includes(name)&&!values.every(value=>safe(value,known(file)))){shared.delete(name);changed=true;}
      for(const [name,values] of variables)if(names.get(file).has("="+name)&&!values.every(value=>safe(value,known(file)))){names.get(file).delete("="+name);changed=true;}
    }
  }
  return known;
}
module.exports = { trusted, unescaped };
