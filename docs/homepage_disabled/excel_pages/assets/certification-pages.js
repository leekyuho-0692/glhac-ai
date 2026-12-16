(function(){
  'use strict';
  var page = document.body.dataset.page;
  var COPY = {
    ko:{cakupan:'인증범위',prosedur:'인증절차',home:'← 홈으로',languages:'언어 선택',standard:'적용 기준',
      steps:'인증절차',documents:'준비 서류',documentFlow:'단계별 준비 서류',
      flow:'인증절차 흐름도',flowHint:'이미지를 누르면 새 탭에서 원본을 볼 수 있습니다.',
      loading:'불러오는 중입니다.',error:'자료를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.'},
    id:{cakupan:'Cakupan Sertifikasi',prosedur:'Prosedur Sertifikasi',home:'← Beranda',languages:'Pilih bahasa',standard:'Standar',
      steps:'Prosedur Sertifikasi',documents:'Dokumen',documentFlow:'Dokumen per Tahap',
      flow:'Prosedur Sertifikasi',flowHint:'Klik gambar untuk membuka gambar asli di tab baru.',
      loading:'Memuat data.',error:'Data tidak dapat dimuat. Silakan coba lagi nanti.'}
  };
  // Excel has EN scope names only. All other EN page content falls back to ID,
  // except the explicitly specified EN status badges and the existing shell.
  var lang = 'ko', data = null, failed = false, selectedTab = null;
  var languages = ['ko','en','id'];
  try{
    var saved = localStorage.getItem('glhac-language');
    if(languages.indexOf(saved) !== -1) lang = saved;
  }catch(e){}
  var content = document.getElementById('page-content');
  var message = document.getElementById('load-message');

  function element(tag,className,text){
    var node = document.createElement(tag);
    if(className) node.className = className;
    if(text !== undefined) node.textContent = text;
    return node;
  }
  function copy(){ return COPY[lang] || COPY.id; }
  function localValue(value){ return value[lang] || value.id || ''; }
  function localElement(tag,className,value){
    var node = element(tag,className,localValue(value));
    node.lang = value[lang] ? lang : 'id';
    return node;
  }
  function renderScopes(){
    var groups = new Map();
    data.items.forEach(function(item){
      var key = item.group.id;
      if(!groups.has(key)){
        var section = element('section','scope-group');
        var heading = localElement('h2','section-title',item.group);
        heading.id = 'scope-group-' + groups.size;
        section.setAttribute('aria-labelledby',heading.id);
        var grid = element('div','scope-grid');
        section.append(heading,grid);
        content.appendChild(section);
        groups.set(key,grid);
      }
      var card = element('article','scope-card');
      card.dataset.order = item.order;
      card.append(localElement('h3','',item.name),localElement('p','scope-description',item.description));
      var standard = element('p','scope-standard');
      standard.append(element('strong','',copy().standard),element('span','',item.standard));
      var badge = localElement('span','status-badge',item.badge);
      badge.dataset.status = item.status;
      card.append(standard,badge);
      groups.get(key).appendChild(card);
    });
  }
  function renderSteps(openSteps){
    var section = element('section','procedure-section');
    var title = element('h2','section-title',copy().steps);
    title.id = 'steps-title';
    section.setAttribute('aria-labelledby',title.id);
    var steps = element('div','steps');
    data.steps.forEach(function(item){
      var detail = element('details','step');
      detail.dataset.number = item.number;
      detail.open = openSteps.has(item.number);
      var summary = element('summary');
      var heading = element('span','step-heading');
      heading.append(localElement('span','step-name',item.name),localElement('span','step-actor',item.actor));
      summary.append(element('span','step-number',item.number),heading);
      var body = element('div','step-body');
      var list = element('ul','step-content');
      list.lang = item.content[lang] ? lang : 'id';
      localValue(item.content).forEach(function(line){ list.appendChild(element('li','',line)); });
      body.appendChild(list);
      if(localValue(item.exception)) body.appendChild(localElement('small','step-exception',item.exception));
      detail.append(summary,body);
      steps.appendChild(detail);
    });
    section.append(title,steps);
    content.appendChild(section);
  }
  function renderDocuments(){
    var section = element('section','procedure-section');
    var title = element('h2','section-title',copy().documents);
    title.id = 'documents-title';
    section.setAttribute('aria-labelledby',title.id);
    var tablist = element('div','document-tabs');
    tablist.setAttribute('role','tablist');
    tablist.setAttribute('aria-labelledby',title.id);
    var groups = new Map();
    data.documents.forEach(function(item){
      if(!groups.has(item.tab)) groups.set(item.tab,[]);
      groups.get(item.tab).push(item);
    });
    if(!groups.has(selectedTab)) selectedTab = groups.keys().next().value;
    var tabs = [], panels = [];
    function select(index,focus){
      selectedTab = tabs[index].textContent;
      tabs.forEach(function(tab,i){
        tab.setAttribute('aria-selected',String(i === index));
        tab.tabIndex = i === index ? 0 : -1;
        panels[i].hidden = i !== index;
      });
      if(focus) tabs[index].focus();
    }
    groups.forEach(function(items,label){
      var index = tabs.length;
      var tab = element('button','document-tab',label);
      tab.lang = 'id'; tab.type = 'button'; tab.id = 'document-tab-' + index;
      tab.setAttribute('role','tab');
      tab.setAttribute('aria-controls','document-panel-' + index);
      tab.setAttribute('aria-selected',String(label === selectedTab));
      tab.tabIndex = label === selectedTab ? 0 : -1;
      tab.addEventListener('click',function(){ select(index,false); });
      tab.addEventListener('keydown',function(event){
        var next = index;
        if(event.key === 'ArrowRight') next = (index + 1) % tabs.length;
        else if(event.key === 'ArrowLeft') next = (index + tabs.length - 1) % tabs.length;
        else if(event.key === 'Home') next = 0;
        else if(event.key === 'End') next = tabs.length - 1;
        else return;
        event.preventDefault(); select(next,true);
      });
      var panel = element('div','document-panel');
      panel.id = 'document-panel-' + index;
      panel.setAttribute('role','tabpanel');
      panel.setAttribute('aria-labelledby',tab.id);
      panel.tabIndex = 0; panel.hidden = label !== selectedTab;
      var list = element('ul','document-list');
      items.forEach(function(item){
        var row = element('li','document-item');
        var heading = element('div','document-heading');
        var badge = localElement('span','audience-badge',item.audience);
        badge.dataset.audience = item.audience.id;
        heading.append(localElement('h3','document-name',item.name),badge);
        row.appendChild(heading);
        if(localValue(item.note)) row.appendChild(localElement('p','document-note',item.note));
        list.appendChild(row);
      });
      panel.appendChild(list);
      tabs.push(tab); panels.push(panel); tablist.appendChild(tab);
    });
    section.append(title,tablist);
    panels.forEach(function(panel){ section.appendChild(panel); });
    content.appendChild(section);
  }
  function render(){
    var labels = copy();
    document.documentElement.lang = lang;
    document.title = labels[page] + ' · GLHAC';
    document.getElementById('page-title').textContent = labels[page];
    document.getElementById('page-title').lang = lang === 'en' ? 'id' : lang;
    document.getElementById('home-link').textContent = lang === 'en' ? '← Home' : labels.home;
    document.getElementById('languages').setAttribute('aria-label',lang === 'en' ? 'Select language' : labels.languages);
    document.querySelectorAll('.lang-btn').forEach(function(button){
      button.setAttribute('aria-pressed',String(button.dataset.lang === lang));
    });
    if(page === 'prosedur'){
      document.getElementById('process-flow').alt = labels.flow;
      document.getElementById('document-flow').alt = labels.documentFlow;
      document.getElementById('document-flow-title').textContent = labels.documentFlow;
      document.querySelectorAll('.flowchart-hint').forEach(function(hint){ hint.textContent = labels.flowHint; });
      document.querySelectorAll('.flowchart').forEach(function(link){ link.setAttribute('aria-label',link.querySelector('img').alt + '. ' + labels.flowHint); });
    }
    var openSteps = new Set(Array.from(content.querySelectorAll('details[open]'),function(step){ return step.dataset.number; }));
    content.replaceChildren();
    message.hidden = !!data;
    message.textContent = failed ? labels.error : labels.loading;
    if(!data) return;
    content.lang = lang === 'en' ? 'id' : lang;
    if(page === 'cakupan') renderScopes();
    else { renderSteps(openSteps); renderDocuments(); }
  }
  document.querySelectorAll('.lang-btn').forEach(function(button){
    button.addEventListener('click',function(){
      lang = button.dataset.lang;
      try{ localStorage.setItem('glhac-language',lang); }catch(e){}
      render();
    });
  });
  if(page === 'prosedur'){
    var image = document.getElementById('process-flow');
    var source = image.parentNode.querySelector('source');
    var media = window.matchMedia(source.media);
    function updateFlowLink(){
      document.getElementById('process-flow-link').setAttribute('href',media.matches ? source.getAttribute('srcset') : image.getAttribute('src'));
    }
    media.addEventListener('change',updateFlowLink);
    updateFlowLink();
  }
  render();
  fetch('../data/' + page + '.json').then(function(response){
    if(!response.ok) throw new Error('Unable to load data');
    return response.json();
  }).then(function(value){
    if(page === 'cakupan' ? !Array.isArray(value.items) : (!Array.isArray(value.steps) || !Array.isArray(value.documents))){
      throw new Error('Invalid page data');
    }
    data = value;
    render();
  }).catch(function(){
    data = null; failed = true; render();
  });
})();
