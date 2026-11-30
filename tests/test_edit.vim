" Editing in place, end to end against tests/fake_backend.py. Run by
" test_smoke.py; failures go to the file named by $CHITCHAT_TEST_OUT.

set nocompatible hidden noswapfile
let g:mapleader = '\'
execute 'set runtimepath^=' . fnameescape($CHITCHAT_ROOT)
runtime plugin/chitchat.vim
let g:chitchat_python = $CHITCHAT_FAKE

" Wait for the edit in progress to land.
function! Wait() abort
  for _ in range(250)
    sleep 20m
    if !s:busy()
      return
    endif
  endfor
  call add(v:errors, 'timed out waiting for the edit')
endfunction

function! s:busy() abort
  return chitchat#statusline() =~# 'thinking'
endfunction

function! Signs() abort
  return map(sign_getplaced(bufnr(''), {'group': 'chitchat'})[0].signs, 'v:val.lnum')
endfunction

" The old lines shown, top to bottom (prop_list() gives them the other way).
function! Old() abort
  return reverse(map(prop_list(1, {'end_lnum': -1, 'types': ['chitchat_old']}), 'v:val.text'))
endfunction

function! Changed() abort
  doautocmd <nomodeline> TextChanged
endfunction

function! Test() abort
  enew
  call setline(1, ['one', 'two', 'three', 'four', 'five'])
  let &undolevels = &undolevels

  " Replace two lines: one change, shown with the old lines above.
  2,3CCEdit upper
  call Wait()
  call assert_equal(['one', 'TWO', 'THREE', 'four', 'five'], getline(1, '$'))
  call assert_equal([2, 3], Signs())
  call assert_equal(['two', 'three'], Old())
  call assert_equal(':call chitchat#next_change(1)<CR>', maparg(']c', 'n'))

  " u undoes it and hides the marks; Ctrl-R brings both back.
  undo
  call Changed()
  call assert_equal(['one', 'two', 'three', 'four', 'five'], getline(1, '$'))
  call assert_equal([], Signs())
  redo
  call Changed()
  call assert_equal([2, 3], Signs())

  " Refine it: inside the change, an edit works on the whole change, and
  " is still shown against the lines as they were first.
  3CCEdit lower
  call Wait()
  call assert_equal(['one', 'two', 'three', 'four', 'five'], getline(1, '$'))
  call assert_equal([], Signs())
  " ...and u goes back to the first version, marks and all.
  undo
  call Changed()
  call assert_equal(['one', 'TWO', 'THREE', 'four', 'five'], getline(1, '$'))
  call assert_equal([2, 3], Signs())

  " Keep it: marks and keys go.
  ChitChatApply
  call assert_equal([], Signs())
  call assert_equal('', maparg(']c', 'n'))

  " Two hunks: drop the second line, change none of the rest.
  1,3CCEdit drop2
  call Wait()
  call assert_equal(['one', 'THREE', 'four', 'five'], getline(1, '$'))
  call assert_equal(['TWO'], Old())
  call assert_equal([], Signs())
  " do on the hunk puts the line back, and there's nothing left to show.
  call cursor(2, 1)
  normal do
  call assert_equal(['one', 'TWO', 'THREE', 'four', 'five'], getline(1, '$'))
  call assert_equal([], Old())

  " The operator, typed: \aej asks for the instruction, and . repeats it on
  " the next motion without asking.
  call cursor(4, 1)
  call feedkeys("\\aejupper\<CR>", 'xt')
  call Wait()
  call assert_equal(['FOUR', 'FIVE'], getline(4, 5))
  ChitChatApply
  call setline(4, ['four', 'five'])
  let &undolevels = &undolevels
  call cursor(4, 1)
  normal .
  call Wait()
  call assert_equal(['FOUR', 'FIVE'], getline(4, 5))
  ChitChatApply
  call setline(4, ['four', 'five'])

  " New code below a line.
  call cursor(5, 1)
  CCEdit! add
  call Wait()
  call assert_equal(['five', 'new one', 'new two'], getline(5, '$'))
  call assert_equal([6, 7], Signs())
  call assert_equal(['new one', 'new two'], map(Signs(), 'getline(v:val)'))
  " Editing elsewhere keeps it. (Typing starts a new undo step; a script
  " has to ask for one.)
  let &undolevels = &undolevels
  call setline(1, 'ONE')
  call Changed()
  call assert_equal([], Signs())

  " A reply with no code changes nothing.
  let before = getline(1, '$')
  1CCEdit talk
  call Wait()
  call assert_equal(before, getline(1, '$'))

  " Stopping part-way changes nothing either.
  1,2CCEdit slow
  sleep 300m
  CCStop
  call Wait()
  call assert_equal(before, getline(1, '$'))
  call assert_equal([], prop_list(1, {'end_lnum': -1, 'types': ['chitchat_ghost', 'chitchat_anchor']}))

  " A count on \aee, and a Visual selection.
  enew!
  call setline(1, ['a', 'b', 'c', 'd'])
  call feedkeys("2\\aeeupper\<CR>", 'xt')
  call Wait()
  call assert_equal(['A', 'B', 'c', 'd'], getline(1, '$'))
  ChitChatApply
  call feedkeys("jjVj\\aeupper\<CR>", 'xt')
  call Wait()
  call assert_equal(['A', 'B', 'C', 'D'], getline(1, '$'))
  " The status line says when memory is less than on (the fake runs it light).
  call assert_match('memory light', chitchat#statusline())
endfunction

try
  call Test()
catch
  call add(v:errors, v:exception . ' at ' . v:throwpoint)
endtry
call writefile(v:errors, $CHITCHAT_TEST_OUT)
qa!
