" chitchat.vim - a chat bar along the bottom of Vim for pair-programming with
" any OpenAI-compatible model, or a local MLX one.
" Author: Jim Morrish
" License: MIT

if exists('g:loaded_chitchat') || !has('job') || !has('channel') || v:version < 802
  finish
endif
let g:loaded_chitchat = 1

" :ChitChat              open or jump to the chat bar; from the bar, back to the file
" :'<,'>ChitChat         attach the selected lines to your next message
" :'<,'>ChitChat {text}  ask about the selection (or the file) straight away
" :ChitChat /{command}   run a chat command, e.g. :ChitChat /list
" :ChitChatApply         put the last reply's code block back into the file
" :ChitChatModel [name]  show or switch the model (Tab completes local ones)
" :ChitChatServer [start [model]|stop]   the local MLX server
" :ChitChatKey           save an API key in the macOS Keychain, typed hidden
" Each also has a short name with CC in place of ChitChat (:CC, :CCApply,
" :CCModel...), unless g:chitchat_no_short_commands is set.
" See :help chitchat.
let s:commands = {
      \ '': '-range -nargs=* {} call chitchat#open(<range>, <line1>, <line2>, <q-args>)',
      \ 'Apply': '-bar -bang -range {} call chitchat#apply(<range>, <line1>, <line2>, <bang>0)',
      \ 'Stop': '-bar {} call chitchat#stop()',
      \ 'Quit': '-bar {} call chitchat#quit()',
      \ 'Model': '-bar -nargs=? -complete=customlist,chitchat#complete_model {} call chitchat#model(<q-args>)',
      \ 'Server': '-bar -nargs=* -complete=customlist,chitchat#complete_server {} call chitchat#server(<q-args>)',
      \ 'Key': '-bar {} call chitchat#key()'}
let s:taken = getcompletion('CC', 'command')  " short names something else has
for [s:name, s:def] in items(s:commands)
  execute 'command! ' . substitute(s:def, '{}', 'ChitChat' . s:name, '')
  if !get(g:, 'chitchat_no_short_commands', 0) && index(s:taken, 'CC' . s:name) < 0
    execute 'command ' . substitute(s:def, '{}', 'CC' . s:name, '')
  endif
endfor
unlet s:commands s:name s:def s:taken

" Remember the last ordinary window in each tab: that's the file under discussion.
augroup chitchat
  autocmd!
  autocmd WinEnter,BufWinEnter * if &buftype ==# '' | let t:chitchat_src = win_getid() | endif
augroup END

if !get(g:, 'chitchat_no_mappings', 0)
  for [s:mode, s:lhs, s:rhs] in [
        \ ['n', '<Leader>ai', ':ChitChat<CR>'],
        \ ['x', '<Leader>ai', ':ChitChat<CR>'],
        \ ['n', '<Leader>aa', ':ChitChatApply<CR>'],
        \ ['x', '<Leader>aa', ':ChitChatApply<CR>']]
    if empty(maparg(s:lhs, s:mode))
      execute s:mode . 'noremap <silent> ' . s:lhs . ' ' . s:rhs
    endif
  endfor
  unlet s:mode s:lhs s:rhs
endif
