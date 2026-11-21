" chitchat.vim - chat bar and backend job. See plugin/chitchat.vim.
" Author: Jim Morrish
" License: MIT

let s:root = expand('<sfile>:p:h:h')
let s:job = v:null
let s:buf = -1          " the chat buffer (a prompt buffer)
let s:model = ''
let s:models = []       " local MLX model names, for completion
let s:state = ''        " what the backend is busy with, e.g. loading model
let s:busy = 0          " a reply is streaming
let s:reply = ''        " text of the reply so far
let s:reply_lnum = 0    " chat buffer line where the reply starts
let s:reply_len = 0     " lines of the reply shown so far
let s:last_reply = ''   " the last complete reply
let s:pending_sel = {}  " selection to attach to the next message
let s:last_sel = {}     " selection sent with the last message, for :ChitChatApply
let s:send_file = get(g:, 'chitchat_send_file', 1)

let s:PROMPT = 'You: '
let s:HELP = 'Type a question at "You:" and press Enter. Commands start with / at the same prompt:'
      \ . ' /model [name], /models [filter], /server [start|stop], /key, /file on|off, /drop,'
      \ . ' /apply, /yank, /new <name>, /load <id>, /list, /history, /clear, /quit.'
      \ . ' Esc then g? lists keys; :help chitchat for more.'
let s:KEYS = [
      \ 'In the bar (Esc for Normal mode; i or A goes back to typing at the prompt):',
      \ '  [[ ]]     previous / next reply        yc   yank the code block under the cursor',
      \ '  v V       start a selection, then y    yr   yank the reply under the cursor',
      \ '  Ctrl-W k  back to your file (or <Leader>ai)   q  close the bar   Ctrl-C  stop a reply',
      \ '  g?        this list                    /help  all commands',
      \ 'Yanks go to the unnamed register and the clipboard: p pastes in Vim, Cmd-V elsewhere.',
      \ 'In a file, without the mouse: V and j/k select lines, then <Leader>ai (or :ChitChat).']

" Highlights for the chat bar, in colours that read well on a dark background
" (no red, nothing faint). Override ChitChatYou, ChitChatError, etc. to taste.
let s:COLOURS = {
      \ 'You':   'cterm=bold ctermfg=117 gui=bold guifg=#87d7ff',
      \ 'Bot':   'cterm=bold ctermfg=231 gui=bold guifg=#ffffff',
      \ 'Info':  'ctermfg=152 guifg=#afd7d7',
      \ 'Ok':    'ctermfg=120 guifg=#87ff87',
      \ 'Warn':  'ctermfg=228 guifg=#ffff87',
      \ 'Error': 'cterm=bold ctermfg=213 gui=bold guifg=#ff87ff',
      \ 'Hint':  'ctermfg=152 guifg=#afd7d7'}
function! s:colours() abort
  for [name, spec] in items(s:COLOURS)
    execute 'highlight default ChitChat' . name . ' ' . spec
  endfor
endfunction
call s:colours()
augroup chitchat_colours
  autocmd!
  autocmd ColorScheme * call s:colours()  " :colorscheme clears them
augroup END

if has('textprop')
  for s:name in ['You', 'Bot', 'Info', 'Ok', 'Warn', 'Error']
    if empty(prop_type_get('chitchat_' . tolower(s:name)))
      call prop_type_add('chitchat_' . tolower(s:name), {'highlight': 'ChitChat' . s:name})
    endif
  endfor
  unlet s:name
endif

" The main hint goes at the right of the bar's status line. Hints beside code
" blocks are virtual text (Vim 9 and later): they aren't in the buffer, so
" they're never yanked or sent.
let s:show_tip = get(g:, 'chitchat_hints', 1)
let s:tip = ''
let s:hints = s:show_tip && has('textprop') && has('patch-9.0.1000')
let s:reply_span = []   " [first, last] chat buffer lines of the last reply
if s:hints
  if empty(prop_type_get('chitchat_hint'))
    call prop_type_add('chitchat_hint', {'highlight': 'ChitChatHint'})
  endif
endif

" --- the backend job ---

function! s:running() abort
  return type(s:job) == v:t_job && job_status(s:job) ==# 'run'
endfunction

" The Python to run the backend with: g:chitchat_python, else the venv that
" install.sh makes, else python3.
function! s:python() abort
  if exists('g:chitchat_python')
    return g:chitchat_python
  endif
  let venv = s:root . '/.venv/bin/python'
  return executable(venv) ? venv : 'python3'
endfunction

function! s:start() abort
  if s:running()
    return
  endif
  call s:say('Starting chitchat...', 'info')
  let env = {}
  if exists('g:chitchat_max_context')
    let env.CHITCHAT_MAX_CONTEXT = string(g:chitchat_max_context)
  endif
  let s:job = job_start([s:python(), '-u', s:root . '/chitchat_vim.py'], {
        \ 'mode': 'nl', 'cwd': getcwd(), 'env': env, 'noblock': 1,
        \ 'out_cb': function('s:on_out'), 'err_cb': function('s:on_err'),
        \ 'exit_cb': function('s:on_exit')})
  if job_status(s:job) !=# 'run'
    call s:say('Could not start ' . s:python()
          \ . ' (run install.sh, or set g:chitchat_python to a Python with requirements.txt installed).', 'error')
  endif
endfunction

function! s:send(msg) abort
  call s:start()
  if s:running()
    call ch_sendraw(s:job, json_encode(a:msg) . "\n")
  endif
endfunction

function! s:on_out(ch, line) abort
  try
    let msg = json_decode(a:line)
  catch
    let msg = v:null
  endtry
  if type(msg) != v:t_dict
    call s:say(a:line, 'info')
    return
  endif
  let type = get(msg, 'type', '')
  if type ==# 'ready'
    let s:model = msg.model
    let s:models = get(msg, 'models', [])
    call s:say('Using ' . s:model . '. ' . s:HELP, 'info')
    redrawstatus!
  elseif type ==# 'model'
    let s:model = msg.model
    redrawstatus!
  elseif type ==# 'state'
    let s:state = msg.text
    redrawstatus!
  elseif type ==# 'info'
    call s:say(msg.text, msg.level ==# 'markdown' ? '' : msg.level)
  elseif type ==# 'start'
    call s:begin_reply()
  elseif type ==# 'chunk'
    call s:add_chunk(msg.text)
  elseif type ==# 'done'
    call s:end_reply(msg.interrupted)
  elseif type ==# 'cancelled'
    " No reply is coming (the server didn't start, or Ctrl-C while it loaded).
    let s:busy = 0
    call s:refresh_hints()
    redrawstatus!
  endif
endfunction

function! s:on_err(ch, line) abort
  call s:say(a:line, 'error')
endfunction

function! s:on_exit(job, status) abort
  if s:busy
    call s:end_reply(1)
  endif
  let s:model = ''
  let s:state = ''
  call s:say('chitchat stopped' . (a:status ? ' (exit ' . a:status . ')' : '')
        \ . '. Send a message to restart it.', a:status ? 'warn' : 'info')
  redrawstatus!
endfunction

" --- the chat buffer ---

function! s:linecount() abort
  return get(get(getbufinfo(s:buf), 0, {}), 'linecount', 0)
endfunction

" Highlight lines {first}..{last} of the chat buffer with a text property.
function! s:highlight(first, last, kind) abort
  if empty(a:kind) || !has('textprop')
    return
  endif
  for lnum in range(a:first, a:last)
    let len = strlen(get(getbufline(s:buf, lnum), 0, ''))
    if len
      call prop_add(lnum, 1, {'bufnr': s:buf, 'length': len, 'type': 'chitchat_' . a:kind})
    endif
  endfor
endfunction

" Add text above the prompt line, highlighted as {kind} (info, ok, warn, error).
function! s:say(text, kind) abort
  if !bufloaded(s:buf)
    if a:kind ==# 'error'
      echohl ChitChatError | echomsg 'chitchat: ' . a:text | echohl None
    endif
    return
  endif
  let lines = type(a:text) == v:t_list ? a:text : split(a:text, "\n", 1)
  let at = s:linecount() - 1
  call appendbufline(s:buf, at, lines)
  call s:highlight(at + 1, at + len(lines), a:kind)
  call s:refresh_hints()
  call s:scroll()
endfunction

" How to type a mapping, given the user's leader, or the command without mappings.
function! s:key(lhs, cmd) abort
  if get(g:, 'chitchat_no_mappings', 0)
    return a:cmd
  endif
  let leader = get(g:, 'mapleader', '\')
  let leader = leader ==# ' ' ? '<Space>' : leader
  " & and ~ mean something in a substitute() replacement, as \ does.
  return substitute(a:lhs, '<Leader>', escape(leader, '\&~'), '')
endfunction

function! s:hint(buf, lnum, text, align) abort
  call prop_add(a:lnum, 0, {'bufnr': a:buf, 'type': 'chitchat_hint', 'text': a:text,
        \ 'text_align': a:align, 'text_padding_left': 3, 'text_wrap': 'truncate'})
endfunction

" What's worth knowing right now, beside the prompt; and beside each code
" block of the last reply, how to use it.
function! s:refresh_hints() abort
  if !s:show_tip || !bufloaded(s:buf)
    return
  endif
  if s:hints
    call prop_remove({'type': 'chitchat_hint', 'bufnr': s:buf, 'all': 1})
  endif
  let code = s:last_code_block() isnot v:null
  let target = !empty(s:last_sel) ? printf('lines %d-%d', s:last_sel.start, s:last_sel.end) : ''
  if s:busy
    let tip = 'Ctrl-C stops the reply · Ctrl-W k back to your file'
  elseif !empty(s:state)
    let tip = 'Ctrl-C cancels'
  elseif !empty(s:pending_sel)
    let tip = printf('lines %d-%d go with your next message · /drop detaches them',
          \ s:pending_sel.start, s:pending_sel.end)
  elseif code && !empty(target)
    let tip = '/apply shows the code over ' . target . ' as a diff · Esc yc copies it'
  elseif code
    let tip = 'Esc yc copies the code · or select lines in your file, then '
          \ . s:key('<Leader>aa', ':CCApply')
  elseif empty(s:last_reply)
    let tip = 'Enter sends · in your file, V j ' . s:key('<Leader>ai', ':CC')
          \ . ' asks about lines · /help'
  else
    let tip = 'Esc to read back: [[ ]] between replies, yr copies one · q closes'
  endif
  if tip !=# s:tip
    let s:tip = tip
    redrawstatus!
  endif
  " Closing fences of the last reply's code blocks.
  if !s:hints || s:busy || len(s:reply_span) != 2
        \ || get(getbufline(s:buf, s:reply_span[0] - 1), 0, '') !=# 'Assistant:'
    return
  endif
  let fences = filter(range(s:reply_span[0], s:reply_span[1]),
        \ 'get(getbufline(s:buf, v:val), 0, "") =~# "^\\s*```"')
  let closing = filter(copy(fences), 'v:key % 2')
  for lnum in closing
    let last = lnum == closing[-1]
    call s:hint(s:buf, lnum, 'yc copies this block'
          \ . (last && !empty(target) ? ' · /apply puts it over ' . target : ''), 'after')
  endfor
endfunction

" Keep the bar showing the latest text, unless you're in it reading back.
function! s:scroll() abort
  let win = bufwinid(s:buf)
  if win != -1 && win != win_getid()
    call win_execute(win, 'normal! G')
  endif
endfunction

function! s:begin_reply() abort
  let s:busy = 1
  let s:reply = ''
  let s:reply_len = 0
  call s:say(['', 'Assistant:'], 'bot')
  let s:reply_lnum = s:linecount()
  redrawstatus!
endfunction

function! s:add_chunk(text) abort
  let s:reply .= a:text
  if !bufloaded(s:buf) || !s:reply_lnum
    return
  endif
  let lines = split(substitute(s:reply, "\r", '', 'g'), "\n", 1)
  " Only the last line shown so far can have changed; the rest are new.
  if s:reply_len
    call setbufline(s:buf, s:reply_lnum + s:reply_len - 1, lines[s:reply_len - 1])
  endif
  if len(lines) > s:reply_len
    call appendbufline(s:buf, s:reply_lnum + s:reply_len - 1, lines[s:reply_len :])
  endif
  let s:reply_len = len(lines)
  call s:scroll()
endfunction

function! s:end_reply(interrupted) abort
  let s:busy = 0
  if a:interrupted
    call s:say('(interrupted)', 'info')
  else
    let s:last_reply = s:reply
    let s:reply_span = s:reply_lnum ? [s:reply_lnum, s:reply_lnum + s:reply_len - 1] : []
  endif
  let s:reply_lnum = 0
  call s:say('', '')
  redrawstatus!
endfunction

function! s:setup_buffer() abort
  setlocal buftype=prompt bufhidden=hide noswapfile nobuflisted
  setlocal filetype=markdown
  setlocal wrap linebreak nonumber norelativenumber nolist nospell signcolumn=no
  setlocal statusline=%!chitchat#statusline()
  silent! file ChitChat
  let s:buf = bufnr('')
  call prompt_setprompt(s:buf, s:PROMPT)
  call prompt_setcallback(s:buf, function('s:on_submit'))
  call prompt_setinterrupt(s:buf, function('chitchat#stop'))
  nnoremap <buffer> <silent> q :close<CR>
  nnoremap <buffer> <silent> <C-c> :call chitchat#stop()<CR>
  nnoremap <buffer> <silent> g? :call <SID>say(<SID>keys(), 'info')<CR>
  nnoremap <buffer> <silent> ]] :call search('^Assistant:$', 'W')<CR>
  nnoremap <buffer> <silent> [[ :call search('^Assistant:$', 'bW')<CR>
  nnoremap <buffer> <silent> yc :call <SID>yank_block()<CR>
  nnoremap <buffer> <silent> yr :call <SID>yank_reply()<CR>
  " Typing at the prompt marks the buffer modified, which would block :qa.
  augroup chitchat_buffer
    autocmd!
    autocmd QuitPre,ExitPre * if bufexists(s:buf) | call setbufvar(s:buf, '&modified', 0) | endif
  augroup END
endfunction

" Open the bar if it's closed; {focus} moves the cursor into it.
function! s:open_bar(focus) abort
  let here = win_getid()
  let win = bufwinid(s:buf)
  if win == -1
    let height = get(g:, 'chitchat_height', 12)
    if bufloaded(s:buf)
      execute 'botright sbuffer ' . s:buf
      execute 'resize ' . height
    else
      execute 'botright ' . height . 'new'
      call s:setup_buffer()
    endif
    setlocal winfixheight
    let win = win_getid()
    if getbufvar(winbufnr(here), '&buftype') ==# ''
      let t:chitchat_src = here  " not the bar, which looked like a file for a moment
    endif
  endif
  call s:start()
  call win_gotoid(a:focus ? win : here)
  if a:focus
    startinsert!
  endif
endfunction

function! chitchat#statusline() abort
  let state = !empty(s:state) ? ' · ' . s:state . '…' : s:busy ? ' · thinking…'
        \ : (s:running() && empty(s:model) ? ' · starting…' : '')
  let sel = empty(s:pending_sel) ? '' :
        \ printf(' · lines %d-%d attached', s:pending_sel.start, s:pending_sel.end)
  let file = s:send_file ? '' : ' · file not sent'
  let left = ' ChitChat' . (empty(s:model) ? '' : ' · ' . s:model) . state . sel . file
  let tip = s:show_tip && !empty(s:tip) ? '%<%=' . substitute(s:tip, '%', '%%', 'g') . ' ' : ''
  return substitute(left, '%', '%%', 'g') . tip
endfunction

" --- sending messages ---

" The window showing the file under discussion.
function! s:source_win() abort
  let win = get(t:, 'chitchat_src', 0)
  if win_id2win(win) && getbufvar(winbufnr(win), '&buftype') ==# ''
    return win
  endif
  for nr in range(1, winnr('$'))
    if getbufvar(winbufnr(nr), '&buftype') ==# ''
      return win_getid(nr)
    endif
  endfor
  return 0
endfunction

function! s:file_info(buf, cursor) abort
  return {'name': fnamemodify(bufname(a:buf), ':~:.'),
        \ 'filetype': getbufvar(a:buf, '&filetype'),
        \ 'lines': getbufline(a:buf, 1, '$'),
        \ 'cursor': a:cursor,
        \ 'modified': getbufvar(a:buf, '&modified') ? v:true : v:false}
endfunction

" Files that may hold secrets: never sent whole, only lines you select.
" Add your own patterns (matched against the full path) in g:chitchat_private.
let s:PRIVATE = ['/\.env\%(\.[^/]*\)\=$', '\.env$', '/\.netrc$', '/\.npmrc$', '/\.pypirc$',
      \ '/\.git-credentials$', '/credentials\%(\.[^/]*\)\=$', '/id_\%(rsa\|dsa\|ecdsa\|ed25519\)$',
      \ '\.\%(pem\|key\|p12\|pfx\|kdbx\|gpg\|asc\|keychain-db\)$', '\csecret[^/]*$',
      \ '/\.ssh/', '/\.aws/', '/\.gnupg/', '/\.kube/config$', '/\.docker/config\.json$',
      \ '/\.config/gh/hosts\.yml$']

function! s:private(buf) abort
  let path = fnamemodify(bufname(a:buf), ':p')
  for pat in s:PRIVATE + get(g:, 'chitchat_private', [])
    if path =~# pat
      return 1
    endif
  endfor
  return 0
endfunction

function! s:ask(text) abort
  if s:busy
    call s:say('Still working on your last message: wait, or Ctrl-C to stop it.', 'warn')
    return
  endif
  let file = v:null
  let sel = v:null
  let s:last_sel = {}
  if !empty(s:pending_sel) && bufloaded(s:pending_sel.buf)
    let s:last_sel = s:pending_sel
    let file = s:file_info(s:pending_sel.buf, s:pending_sel.start)
    let s:last_sel.lines = file.lines[s:pending_sel.start - 1 : s:pending_sel.end - 1]
    let sel = {'start': s:pending_sel.start, 'end': s:pending_sel.end}
    " From a private file, only the lines you picked go, not the rest of it.
    let file.private = s:private(s:pending_sel.buf) ? v:true : v:false
  elseif s:send_file
    let win = s:source_win()
    if win && s:private(winbufnr(win))
      call s:say(fnamemodify(bufname(winbufnr(win)), ':t') . ' looks private (it may hold'
            \ . ' secrets), so it isn''t sent. To share part of it, select those lines.', 'info')
    elseif win
      let file = s:file_info(winbufnr(win), line('.', win))
    endif
  endif
  let s:pending_sel = {}
  call s:send({'cmd': 'chat', 'text': a:text, 'file': file, 'selection': sel})
  " Busy from now, not just once the reply starts: the model may need loading
  " first, and a second message meanwhile would get a second reply.
  let s:busy = s:running()
  call s:refresh_hints()
  redrawstatus!
endfunction

function! s:on_submit(text) abort
  " The line just entered is above the new prompt line.
  if has('textprop')
    call prop_add(s:linecount() - 1, 1,
          \ {'bufnr': s:buf, 'length': strlen(s:PROMPT) - 1, 'type': 'chitchat_you'})
  endif
  let text = trim(a:text)
  if empty(text)
    call s:refresh_hints()
    return
  endif
  if text[0] !=# '/'
    call s:ask(text)
  elseif text =~? '^/key\s\+\S' && text !~? '^/key\s\+\(status\|forget\)\s*$'
    " A key typed at the prompt: save it, but don't leave it on screen.
    call deletebufline(s:buf, s:linecount() - 1)
    call s:send({'cmd': 'key', 'key': matchstr(text, '^\S\+\s\+\zs\S\+')})
    " It's also in the . register, so . in a file would type it there. That
    " register is read-only, but ending this insert and making a harmless one
    " replaces it.
    call feedkeys("\<Esc>A \<BS>", 'in')
    call s:say('(Key removed from the bar. Next time, /key alone asks for it hidden.)', 'info')
  else
    call s:command(text)
  endif
endfunction

" Run a slash command, in Vim or by the backend.
function! s:command(text) abort
  let text = a:text
  let [cmd, arg] = [tolower(matchstr(text, '^\S*')), trim(matchstr(text, '\s.*'))]
  if cmd ==# '/quit'
    call chitchat#quit()
  elseif cmd ==# '/apply'
    call chitchat#apply(0, 0, 0)
  elseif cmd ==# '/drop'
    let s:pending_sel = {}
    call s:say('Selection dropped.', 'info')
  elseif cmd ==# '/file'
    let s:send_file = arg ==# 'on' ? 1 : arg ==# 'off' ? 0 : !s:send_file
    call s:say('File ' . (s:send_file ? 'sent' : 'not sent') . ' with messages.', 'info')
  elseif cmd ==# '/help' || cmd ==# '/?'
    call s:say([s:HELP] + s:KEYS, 'info')
  elseif cmd ==# '/keys'
    call s:say(s:KEYS, 'info')
  elseif cmd ==# '/yank'
    let code = s:last_code_block()
    let said = code is v:null
          \ ? s:yank_text(split(trim(s:last_reply), "\n", 1), 'the last reply')
          \ : s:yank_text(code, 'the last reply''s code')
    call s:say(substitute(said, '^chitchat: ', '', ''), 'info')
  elseif cmd ==# '/key' && empty(arg)
    call chitchat#key()
  else
    call s:send({'cmd': 'command', 'text': text})
  endif
  call s:refresh_hints()
  redrawstatus!
endfunction

" --- commands ---

function! chitchat#open(range, line1, line2, args) abort
  let in_file = &buftype ==# ''
  if a:range && in_file
    let t:chitchat_src = win_getid()
    let s:pending_sel = {'buf': bufnr(''), 'start': a:line1, 'end': a:line2}
  endif
  if a:args =~# '^/'
    call s:open_bar(0)
    call s:say(s:PROMPT . a:args, 'you')
    call s:command(a:args)
  elseif !empty(a:args)
    call s:open_bar(0)
    call s:say(s:PROMPT . a:args, 'you')
    call s:ask(a:args)
  elseif a:range && in_file
    let name = fnamemodify(bufname(''), ':~:.')  " before we move to the bar
    call s:open_bar(1)
    call s:say(printf('Lines %d-%d of %s attached to your next message (/drop to detach).',
          \ a:line1, a:line2, name), 'info')
  elseif bufnr('') == s:buf
    " From the bar, back to the file (q closes the bar).
    let win = s:source_win()
    if win
      stopinsert
      call win_gotoid(win)
    else
      close
    endif
  else
    call s:open_bar(1)
  endif
endfunction

function! chitchat#stop() abort
  if (s:busy || !empty(s:state)) && s:running()
    call job_stop(s:job, 'int')
  endif
endfunction

function! chitchat#quit() abort
  if s:running()
    call s:send({'cmd': 'command', 'text': '/quit'})
  endif
  let win = bufwinid(s:buf)
  if win != -1
    call win_execute(win, 'close')
  endif
endfunction

" The last fenced code block in the last reply, as a list of lines, or v:null.
function! s:last_code_block() abort
  let block = v:null
  let current = v:null
  let indent = ''
  for line in split(s:last_reply, "\n", 1)
    if line =~# '^\s*```'
      if current is v:null
        let indent = matchstr(line, '^\s*')
        let current = []
      else
        let block = current
        let current = v:null
      endif
    elseif current isnot v:null
      call add(current, line[: strlen(indent) - 1] ==# indent ? line[strlen(indent) :] : line)
    endif
  endfor
  return block
endfunction

" Replace lines {start}..{end} of {buf} with {lines}, as one undo step if the
" buffer is in a window. {end} = {start} - 1 inserts; empty {lines} deletes.
function! s:replace(buf, start, end, lines) abort
  let lines = a:lines
  let win = win_findbuf(a:buf)
  if empty(win)
    if !empty(lines)
      call appendbufline(a:buf, a:end, lines)
    endif
    if a:end >= a:start
      call deletebufline(a:buf, a:start, a:end)
    endif
    return
  endif
  let cmds = empty(lines) ? [] : ['call append(' . a:end . ', lines)']
  if a:end >= a:start
    call add(cmds, 'silent keepjumps ' . a:start . ',' . a:end . 'delete _')
  endif
  call win_execute(win[0], cmds)
endfunction

" Replace a range with the last code block: the range given, else the selection
" sent with the last message. With neither, yank the code instead. Unless
" {bang} or g:chitchat_apply_preview is 0, show a diff to accept first.
function! chitchat#apply(range, line1, line2, ...) abort
  if exists('b:chitchat_proposal')
    call s:accept()
    return
  endif
  let bang = a:0 && a:1
  let code = s:last_code_block()
  if code is v:null
    echo 'chitchat: no code block in the last reply'
    return
  endif
  if a:range && &buftype ==# ''
    let target = {'buf': bufnr(''), 'start': a:line1, 'end': a:line2}
  elseif !empty(s:last_sel) && bufloaded(s:last_sel.buf)
    let target = s:last_sel
    if getbufline(target.buf, target.start, target.end) != target.lines
      echohl WarningMsg
      echo 'chitchat: the selected lines have changed; select the lines to replace and :ChitChatApply'
      echohl None
      return
    endif
  else
    call setreg('"', code, 'l')
    echo printf('chitchat: yanked %d lines of code; paste with p, or select lines and :ChitChatApply',
          \ len(code))
    return
  endif
  if !bang && get(g:, 'chitchat_apply_preview', 1)
    call s:preview(target, code)
    return
  endif
  call s:replace(target.buf, target.start, target.end, code)
  let s:last_sel = {}
  call s:refresh_hints()
  echo printf('chitchat: replaced lines %d-%d of %s with %d lines (u to undo)',
        \ target.start, target.end, fnamemodify(bufname(target.buf), ':~:.'), len(code))
endfunction

" --- previewing a change as a diff ---

" Open a tab diffing the file (left, the real buffer) against the file with
" {code} in place of the target lines (right, a scratch buffer you can edit).
" :w or <Leader>aa there accepts it, q rejects it.
function! s:preview(target, code) abort
  let lines = getbufline(a:target.buf, 1, '$')
  let proposal = (a:target.start > 1 ? lines[: a:target.start - 2] : [])
        \ + a:code + lines[a:target.end :]
  let from = win_getid()
  let name = fnamemodify(bufname(a:target.buf), ':~:.')
  tab split
  execute 'buffer ' . a:target.buf
  diffthis
  let left = win_getid()
  rightbelow vnew
  setlocal buftype=acwrite bufhidden=wipe noswapfile nobuflisted
  silent! execute 'file ' . fnameescape('[proposed] ' . (empty(name) ? 'No Name' : name))
  let &l:filetype = getbufvar(a:target.buf, '&filetype')
  call setline(1, proposal)
  setlocal nomodified
  diffthis
  " orig: the file as the proposal was made from it, so accepting changes only
  " what the proposal changes, even if you edit the file meanwhile.
  let b:chitchat_proposal = {'buf': a:target.buf, 'from': from, 'left': left, 'orig': lines}
  augroup chitchat_proposal
    autocmd! * <buffer>
    autocmd BufWriteCmd <buffer> call s:accept()
    execute 'autocmd BufWipeout <buffer> call timer_start(0, {-> s:proposal_gone('
          \ . left . ', ' . from . ')})'
  augroup END
  nnoremap <buffer> <silent> q :call <SID>close_proposal('chitchat: change rejected')<CR>
  if !get(g:, 'chitchat_no_mappings', 0)
    nnoremap <buffer> <silent> <Leader>aa :call <SID>accept()<CR>
  endif
  let accept = ':w or ' . s:key('<Leader>aa', ':CCApply') . ' accepts'
  let &l:statusline = ' Proposed: ' . escape(name, '%') . ' · ' . accept
        \ . ' · q rejects · edit it first if you like'
  call win_execute(left, 'let &l:statusline = '
        \ . string(' Your file · ]c [c next/previous change · do takes just this one from the right'))
  if s:hints
    call s:hint(bufnr(''), min([a:target.start, line('$')]), accept . ' · q rejects', 'right')
  endif
  call cursor(a:target.start, 1)
  normal! zz
  echo 'chitchat: proposed change on the right (edit it if you like). '
        \ . ':w or <Leader>aa accepts, q rejects'
endfunction

" Where {block} (a list of lines) is in {lines}: the 0-based index nearest
" {near}, or -1.
function! s:find_block(lines, block, near) abort
  let best = -1
  for k in range(0, len(a:lines) - len(a:block))
    if a:lines[k : k + len(a:block) - 1] ==# a:block
          \ && (best < 0 || abs(k - a:near) < abs(best - a:near))
      let best = k
    endif
  endfor
  return best
endfunction

" Put the proposal into the file, changing only the lines it changes.
function! s:accept() abort
  let p = get(b:, 'chitchat_proposal', {})
  if empty(p) || !bufloaded(p.buf)
    echo 'chitchat: the file is no longer loaded'
    return
  endif
  let [orig, new] = [p.orig, getline(1, '$')]
  let cur = getbufline(p.buf, 1, '$')
  " The proposal replaces orig[i .. len(orig)-j-1] with new[i .. len(new)-j-1].
  let [i, n] = [0, min([len(orig), len(new)])]
  while i < n && orig[i] ==# new[i]
    let i += 1
  endwhile
  let j = 0
  while j < n - i && orig[-1 - j] ==# new[-1 - j]
    let j += 1
  endwhile
  let [last, at] = [len(orig) - j - 1, i]
  if cur !=# orig && cur !=# new && orig !=# new
    " The file changed since the preview: find those lines (with a line of
    " context each side) where they are now.
    let [c0, c1] = [max([i - 1, 0]), min([last + 1, len(orig) - 1])]
    let k = c1 >= c0 ? s:find_block(cur, orig[c0 : c1], c0) : -1
    if k < 0
      setlocal modified  " so the :q of a :wq leaves the preview open
      echohl WarningMsg
      echomsg 'chitchat: those lines have changed in the file since the preview; '
            \ . 'q, then apply again'
      echohl None
      return
    endif
    let at = k + i - c0
  endif
  let msg = 'chitchat: nothing to change'
  if cur !=# new && orig !=# new
    call s:replace(p.buf, at + 1, at + last - i + 1, new[i : len(new) - j - 1])
    let msg = printf('chitchat: changed %s (u there to undo)', fnamemodify(bufname(p.buf), ':~:.'))
  endif
  let s:last_sel = {}
  setlocal nomodified
  " Close the tab once the command that got us here is done: for :wq, its :q
  " must close the proposal, not whichever window we'd have gone back to.
  let [buf, from] = [bufnr(''), p.from]
  call timer_start(0, {-> s:finish_proposal(buf, from, msg)})
endfunction

function! s:finish_proposal(buf, from, msg) abort
  let win = bufexists(a:buf) ? get(win_findbuf(a:buf), 0, 0) : 0
  if win
    call win_gotoid(win)
    call s:close_proposal(a:msg)
  else
    call win_gotoid(a:from)
    echo a:msg
  endif
  call s:refresh_hints()
endfunction

" Close the preview tab from the proposal window and go back where we were.
function! s:close_proposal(msg) abort
  let from = get(get(b:, 'chitchat_proposal', {}), 'from', 0)
  setlocal nomodified
  if tabpagenr('$') > 1
    tabclose
  else
    diffoff!
    only
  endif
  call win_gotoid(from)
  redraw
  echo a:msg
endfunction

" The proposal was closed some other way (:q): tidy up its tab.
function! s:proposal_gone(left, from) abort
  if win_id2tabwin(a:left) != [0, 0]
    call win_execute(a:left, 'diffoff')
    if tabpagenr('$') > 1
      call win_execute(a:left, 'silent! close')
    endif
    call win_gotoid(a:from)
  endif
endfunction

" --- models, the server and keys ---

function! chitchat#model(name) abort
  call chitchat#open(0, 0, 0, trim('/model ' . a:name))
endfunction

function! chitchat#server(arg) abort
  call chitchat#open(0, 0, 0, trim('/server ' . a:arg))
endfunction

function! chitchat#complete_model(lead, line, pos) abort
  return filter(copy(s:models), 'stridx(tolower(v:val), tolower(a:lead)) >= 0')
endfunction

function! chitchat#complete_server(lead, line, pos) abort
  if a:line =~# '\<start\s'
    return chitchat#complete_model(a:lead, a:line, a:pos)
  endif
  return filter(['start', 'stop'], 'v:val =~# "^" . a:lead')
endfunction

" Ask for an API key without echoing it, and hand it to the backend over its
" pipe to put in the macOS Keychain. inputsecret() shows only stars and keeps
" the key out of the command-line history.
function! chitchat#key() abort
  call inputsave()
  let key = trim(inputsecret('API key (hidden; paste, then Enter; empty cancels): '))
  call inputrestore()
  redraw
  if empty(key)
    echo 'chitchat: no key entered'
    return
  endif
  if !bufloaded(s:buf)
    call s:open_bar(0)
  endif
  call s:send({'cmd': 'key', 'key': key})
  let key = ''
endfunction

" --- yanking from the bar ---

function! s:keys() abort
  return s:KEYS
endfunction

" Returns the message it echoes, for the bar.
function! s:yank_text(lines, what) abort
  if empty(a:lines) || a:lines == ['']
    echo 'chitchat: nothing to yank'
    return 'chitchat: nothing to yank'
  endif
  call setreg('"', a:lines, 'l')
  if has('clipboard')
    call setreg('+', a:lines, 'l')
  elseif executable('pbcopy')
    call system('pbcopy', join(a:lines, "\n") . "\n")
  endif
  let msg = printf('chitchat: yanked %d lines of %s (p pastes it; Cmd-V outside Vim)',
        \ len(a:lines), a:what)
  echo msg
  return msg
endfunction

" The fenced code block the cursor is in (fence lines included), else the
" last reply's last block.
function! s:yank_block() abort
  let fence = '^\s*```'
  let top = max([search('^Assistant:$', 'bcnW'), 1])
  let here = line('.')
  " Fences from the reply's start up to the cursor: odd means we're inside one.
  let opened = len(filter(getline(top, here), 'v:val =~# fence')) % 2
  if opened
    let open = search(fence, 'bcnW')
    let close = search(fence, 'nW')
    if close
      call s:yank_text(getline(open + 1, close - 1), 'code')
      return
    endif
  elseif getline(here) =~# fence
    " On a closing fence: the block above.
    let open = search(fence, 'bnW')
    call s:yank_text(getline(open + 1, here - 1), 'code')
    return
  endif
  let code = s:last_code_block()
  call s:yank_text(code is v:null ? [] : code, 'the last reply''s code')
endfunction

" The reply the cursor is in: from its Assistant: header to the next prompt.
function! s:yank_reply() abort
  let start = search('^Assistant:$', 'bcnW')
  if !start
    echo 'chitchat: not in a reply'
    return
  endif
  let end = search('^\V' . escape(s:PROMPT, '\'), 'nW')
  let lines = getline(start + 1, end ? end - 1 : '$')
  while !empty(lines) && lines[-1] =~# '^\s*$\|^(interrupted)$'
    call remove(lines, -1)
  endwhile
  call s:yank_text(lines, 'the reply')
endfunction
