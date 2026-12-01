# TODO List for chitchat.py

## High Priority
- [ ] Add a summary title for each thread
- [x] Add /history command to show conversation history
- [ ] Show thread in /list as soon as defined, not after first save, mark as empty.
- [x] OpenAI API Call: No overloads for "create" match the provided arguments
- [x] Bug, multi-line paste causes loop on each line
- [ ] Bug, model doesn't learn from mistakes in session, and sticks rigidly to training
- [ ] Small inconsistency: chitchat_serve.py's default --embed-model path ignores MLX_MODELS_ROOT.

## Medium Priority
- [ ] Review max messages and buffer assumptions
- [ ] Add model params, such as max tokens, etc. to the .env file
- [x] Tidy up the command list clustered in the top right of the screen

## Low Priority
- [x] Add markdown handling using rich console
- [x] Add chat history db file matching the script filename
- [x] Add .env file for model, API, and secret (exclude via .gitignore)
- [x] Chat /export to markdown file

