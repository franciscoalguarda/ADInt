from requests import get
import os

SERVER = "http://127.0.0.1:8000"


def main():

    # Get the list of files
    response = get(SERVER + "/files_json")

    files = response.json()

    print("Files available:")
    print(files)

    # Create directory to store downloaded files
    if not os.path.exists("downloads"):
        os.makedirs("downloads")

    # Download each file
    for filename in files:

        print("Downloading:", filename)

        response = get(SERVER + "/getFile/" + filename)

        with open("downloads/" + filename, "wb") as file:
            file.write(response.content)

    print("All files downloaded.")


if __name__ == "__main__":
    main()