export function linePicker(button, list, {preview, restore, commit, signal}) {
 const wrapper = button.parentElement;
 let active = null;

 function highlight(option) {
  if (!option || active === option) return;
  active?.classList.remove('preview');
  active = option;
  option.classList.add('preview');
  button.setAttribute('aria-activedescendant', option.id);
  preview(option.dataset.type);
 }
 function open() {
  if (button.disabled || !list.hidden) return;
  list.hidden = false;
  button.setAttribute('aria-expanded', 'true');
  const selected = list.querySelector('[aria-selected=true]');
  selected?.scrollIntoView({block:'nearest'});
  highlight(selected);
 }
 function close() {
  if (list.hidden) return;
  list.hidden = true;
  button.setAttribute('aria-expanded', 'false');
  button.removeAttribute('aria-activedescendant');
  active?.classList.remove('preview');
  active = null;
  restore();
 }
 function choose(option) {
  if (!option) return;
  list.querySelector('[aria-selected=true]')?.setAttribute('aria-selected','false');
  option.setAttribute('aria-selected','true');
  button.textContent = option.textContent;
  button.value = option.dataset.type;
  close();
  commit(button.value);
 }
 wrapper.addEventListener('pointerenter', e => { if (e.pointerType !== 'touch') open() }, {signal});
 wrapper.addEventListener('pointerleave', e => { if (e.pointerType !== 'touch') close() }, {signal});
 button.addEventListener('click', open, {signal});
 list.addEventListener('pointerover', e => highlight(e.target.closest('[role=option]')), {signal});
 list.addEventListener('pointerdown', e => { if (e.pointerType === 'mouse') e.preventDefault() }, {signal});
 list.addEventListener('click', e => choose(e.target.closest('[role=option]')), {signal});
 document.addEventListener('pointerdown', e => { if (!wrapper.contains(e.target)) close() }, {signal});
 button.addEventListener('blur', close, {signal});
 window.addEventListener('blur', close, {signal});
 button.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !list.hidden) { e.preventDefault(); close(); return }
  if (e.key === 'Enter' || e.key === ' ') {
   e.preventDefault();
   if (list.hidden) open(); else choose(active);
   return;
  }
  if (!['ArrowDown','ArrowUp','Home','End'].includes(e.key)) return;
  e.preventDefault();
  open();
  if (e.key === 'Home') highlight(list.firstElementChild);
  if (e.key === 'End') highlight(list.lastElementChild);
  if (e.key === 'ArrowDown') highlight(active?.nextElementSibling);
  if (e.key === 'ArrowUp') highlight(active?.previousElementSibling);
  active?.scrollIntoView({block:'nearest'});
 }, {signal});

 function setTypes(types, selected) {
  close();
  button.value = selected;
  list.replaceChildren(...types.map((type, index) => {
   const option = document.createElement('div');
   option.id = 'line-option-' + index;
   option.dataset.type = type;
   option.textContent = type === '默认' ? '默认（所有线型）' : type;
   option.setAttribute('role','option');
   option.setAttribute('aria-selected',String(type === selected));
   if (type === selected) button.textContent = option.textContent;
   return option;
  }));
 }
 return {close, setTypes};
}
