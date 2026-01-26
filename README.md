# chitchat - OpenAI API Wrapper

A simple and colourful command-line interface for interacting with the OpenAI API.  The application uses SQLite for persistent storage of chat threads and Rich for beautiful output.

Converts Markdown into colourful text and supports syntax highlighting using the excellent Rich Python library (https://github.com/Textualize/rich).

## Features

- Easy-to-use interface for chatting with OpenAI models
- Thread management with timestamps
- Error handling for connection issues
- Polite goodbye message at the end of the session!

## Installation

1. Clone the repository
2. Install the required dependencies using `pip install -r requirements.txt`
3. Set up your OpenAI API key in the `.env` file

## Usage

1. Run the script using `python chitchat.py`
2. Follow the prompts to interact with the OpenAI models

## Commands

- `/new`: Start a new conversation thread
- `/list`: List all conversation threads
- `/load <thread_id>`: Load a specific conversation thread
- `/delete <thread_id>`: Delete a specific conversation thread
- `/quit`: Exit the program
- `/help or /?`: To list these command options

## Configuration (.env file)

- `OPENAI_API_KEY`: Your OpenAI API key
- `DEFAULT_MODEL`: The default OpenAI model to use
- `MAX_MESSAGES`: The maximum number of messages to keep in memory

## Contributing

Pull requests are welcome. For major changes, please open an issue first to discuss what you would like to change.

## License

[MIT](https://choosealicense.com/licenses/mit/)