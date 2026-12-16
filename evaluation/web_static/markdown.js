/* Small offline Markdown renderer. Untrusted content only enters text nodes. */
(() => {
  function element(tag, text) { const n=document.createElement(tag);if(text!==undefined)n.textContent=text;return n; }
  function inline(parent, source, depth=0) {
    if(depth>4){parent.append(document.createTextNode(source));return;}
    const pattern=/(`+)([^`\n]+)\1|\*\*([^\n]+?)\*\*|\[([^\]\n]+)\]\(([^\s)]+)\)/g;
    let last=0, match;
    while((match=pattern.exec(source))) {
      parent.append(document.createTextNode(source.slice(last,match.index)));
      if(match[1])parent.append(element('code',match[2]));
      else if(match[3]){const strong=element('strong');inline(strong,match[3],depth+1);parent.append(strong);}
      else {
        let url;
        try {url=new URL(match[5]);} catch(_) {}
        if(url&&['http:','https:'].includes(url.protocol)) {
          const a=element('a',match[4]);a.href=url.href;a.target='_blank';a.rel='noopener noreferrer';parent.append(a);
        }else parent.append(document.createTextNode(match[0]));
      }
      last=pattern.lastIndex;
    }
    parent.append(document.createTextNode(source.slice(last)));
  }
  function cells(line) {
    const result=[];let value='',code=false,escaped=false;
    for(const c of line.trim().replace(/^\|/,'').replace(/\|$/,'')) {
      if(escaped){value+=c;escaped=false;continue;}
      if(c==='\\'){escaped=true;continue;}
      if(c==='`')code=!code;
      if(c==='|'&&!code){result.push(value.trim());value='';}else value+=c;
    }
    result.push(value.trim());return result;
  }
  const separator=line=>/^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
  function render(target, markdown) {
    target.replaceChildren();target.classList.add('markdown');
    const lines=String(markdown).replace(/\r\n?/g,'\n').split('\n');let i=0;
    while(i<lines.length) {
      const line=lines[i];if(!line.trim()){i++;continue;}
      if(/^\s*```/.test(line)) {
        const code=[];i++;while(i<lines.length&&!/^\s*```/.test(lines[i]))code.push(lines[i++]);
        if(i<lines.length)i++;const pre=element('pre');pre.append(element('code',code.join('\n')));target.append(pre);continue;
      }
      if(i+1<lines.length&&line.includes('|')&&separator(lines[i+1])) {
        const table=element('table'),head=element('thead'),body=element('tbody'),tr=element('tr');
        for(const cell of cells(line).slice(0,20)){const th=element('th');inline(th,cell);tr.append(th);}head.append(tr);table.append(head,body);i+=2;
        while(i<lines.length&&lines[i].includes('|')&&lines[i].trim()) {
          const row=element('tr');for(const cell of cells(lines[i++]).slice(0,20)){const td=element('td');inline(td,cell);row.append(td);}body.append(row);
        }
        const wrapper=element('div');wrapper.className='table-scroll';wrapper.append(table);target.append(wrapper);continue;
      }
      const h=line.match(/^\s{0,3}(#{1,6})\s+(.+)$/);
      if(h){const heading=element('h'+Math.min(h[1].length+1,5));inline(heading,h[2]);target.append(heading);i++;continue;}
      if(/^\s*([-*_])(?:\s*\1){2,}\s*$/.test(line)){target.append(element('hr'));i++;continue;}
      const item=line.match(/^\s*(?:([-+*])|(\d+)[.)])\s+(.+)$/);
      if(item) {
        const list=element(item[2]?'ol':'ul');
        while(i<lines.length){const m=lines[i].match(/^\s*(?:([-+*])|(\d+)[.)])\s+(.+)$/);if(!m||Boolean(m[2])!==Boolean(item[2]))break;const li=element('li');inline(li,m[3]);list.append(li);i++;}
        target.append(list);continue;
      }
      if(/^\s*>\s?/.test(line)){const q=element('blockquote');inline(q,line.replace(/^\s*>\s?/,''));target.append(q);i++;continue;}
      const p=element('p'),body=[line];i++;
      while(i<lines.length&&lines[i].trim()&&!/^\s*(#{1,6}\s|```|>|[-+*]\s|\d+[.)]\s)/.test(lines[i])&&!(i+1<lines.length&&separator(lines[i+1])))body.push(lines[i++]);
      inline(p,body.join('\n'));target.append(p);
    }
  }
  function brief(raw, limit=850) {
    if(raw.length<=limit)return raw;
    const start=raw.slice(0,limit);const boundary=start.lastIndexOf('\n\n');
    return (boundary>180?start.slice(0,boundary):start.slice(0,Math.max(start.lastIndexOf('\n'),180)))+'\n\n…';
  }
  window.ChatMarkdown={render,brief};
})();
