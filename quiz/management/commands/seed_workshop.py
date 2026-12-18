"""Create the three workshop quizzes with starter questions.

    python manage.py seed_workshop            # Day 1 opens now, Day 2/3 on the next two days at 3 PM
    python manage.py seed_workshop --reset    # delete existing quizzes (and attempts) first

Edit titles, times and questions afterwards in /admin/.
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from quiz.models import Choice, Question, Quiz, Workshop

# (question, [choices, first one is correct], explanation)
# Content follows the workshop outline: Day 1 LLM applications, Day 2 RAG, Day 3 agentic AI.
DAY_1 = [
    # Follows the "Quick quiz" slide of the Day 1 deck.
    ("Which is the biggest circle: AI, ML or GenAI?",
     ["AI. Machine learning sits inside it, and generative AI sits inside that",
      "Machine learning. AI and generative AI are parts of it",
      "Generative AI. It contains both AI and machine learning",
      "None. They are three separate circles"],
     "Bowls inside bowls: artificial intelligence holds machine learning, which holds deep learning, which holds generative AI. LLMs are the part of generative AI that works with language."),
    ("What does an LLM do at each step?",
     ["Predicts the most likely next token, adds it to the text, then repeats",
      "Searches the internet for the answer",
      "Looks up the full answer in a database",
      "Writes the whole reply in one go, then checks it"],
     "Given the text so far, the model scores every possible token and picks a likely next one. \"Kathmandu is the capital of\" leads to \"Nepal\"."),
    ("What must fit inside the context window?",
     ["The system instructions, the chat history, your question and notes, and the answer being written",
      "Only your latest question",
      "Only the model's answer",
      "Everything the model was trained on"],
     "The context window is the study table. It has a limited size, measured in tokens, and anything that is not on it the model cannot see."),
    ("Where do you put an instruction like \"always answer politely\"?",
     ["In the system prompt",
      "In the user prompt, repeated with every question",
      "In the API key",
      "In the model's response"],
     "The system prompt is the waiter's day-one briefing and stays the same. The user prompt is the customer's order and changes every time."),
    ("What do we call it when an LLM states a wrong fact confidently?",
     ["A hallucination",
      "A token",
      "A system prompt",
      "A context window"],
     "The model predicts likely text, which is not the same as checked facts. Verify anything that matters."),
]

DAY_2 = [
    ("What problem does RAG solve?",
     ["The model doesn't know your documents, so you give it the relevant text along with the question",
      "The model answers too slowly, so you cache its replies",
      "The model costs too much, so you switch to a smaller one",
      "The model's answers are too long, so you shorten them"],
     "RAG, retrieval-augmented generation, finds relevant passages first and passes them to the LLM so the answer is grounded in your information."),
    ("Why are documents split into chunks before indexing?",
     ["So the specific passages relevant to a question can be found and fit in the prompt",
      "So the document takes less disk space",
      "So the model can be trained faster",
      "So each chunk can be translated separately"],
     "Small passages can be matched to a question precisely, and only the useful ones are sent to the model."),
    ("What is an embedding?",
     ["A list of numbers that represents the meaning of a piece of text",
      "A shorter summary of a document",
      "A link to the original PDF",
      "An encrypted copy of the text"],
     "Texts with similar meaning get similar vectors, which is what makes searching by meaning possible."),
    ("In a RAG app, what does vector search return?",
     ["The chunks whose embeddings are closest in meaning to the question",
      "The final answer to the question",
      "Every chunk that contains the exact same words",
      "The longest chunks in the collection"],
     "Vector search is the retrieval step. Generating the answer is the LLM's job, using those chunks as context."),
    ("Your RAG app gives a wrong answer. What should you inspect first?",
     ["The retrieved passages, to see whether the right context reached the model",
      "The colour scheme of the app",
      "The size of the PDF file",
      "The speed of your internet connection"],
     "If the right passage was never retrieved, the model could not have answered well. Missing or irrelevant context is the most common cause."),
]

DAY_3 = [
    ("What makes an AI system an agent?",
     ["The model decides which tool to use and what to do next, step by step",
      "It has a name and a personality",
      "It only answers from its training data",
      "It always gives the same answer to the same question"],
     "An agent combines a model, instructions and tools in a loop: choose a tool, read the result, decide the next step."),
    ("In tool calling, who actually runs the tool?",
     ["Your application code. The model only requests the call",
      "The model runs it inside itself",
      "The user runs it by hand",
      "The tool runs itself on a schedule"],
     "The model outputs a request. Your code executes the function and returns the result."),
    ("What does the model produce when it wants to use a tool?",
     ["The tool's name and its arguments in a structured format",
      "The tool's source code",
      "A paragraph of text describing its feelings about the task",
      "The final answer, skipping the tool"],
     "A tool call is structured data, usually JSON, naming the tool and the arguments to pass."),
    ("What happens to a tool's result?",
     ["It goes back to the model, which uses it to continue or to answer",
      "It is shown to the user and the model never sees it",
      "It is thrown away",
      "It replaces the system message"],
     "This is the iterative control flow: request, execute, return the result, then the model decides what's next."),
    ("An agent has a tool that can delete files. What is the safest design?",
     ["Give it only the permissions it needs and ask the user before risky actions",
      "Let it run without limits so it finishes faster",
      "Hide the tool's actions from the user",
      "Give it every available tool in case one is useful"],
     "Reliability and permissions matter with agents. Limit what tools can do and confirm before anything hard to undo."),
]

# The quiz is the last few minutes of a one-hour session: a short timer, and a
# window just long enough for everyone to get in. Change both per quiz in /admin/.
TIME_LIMIT_MINUTES = 4
OPEN_MINUTES = 6


class Command(BaseCommand):
    help = "Create the three GenAI workshop quizzes with starter questions."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Delete existing quizzes first.")

    def handle(self, *args, reset, **options):
        # The default workshop (the same one the migration creates). Only its quizzes
        # are checked or reset, so other workshops are never touched.
        workshop, _ = Workshop.objects.get_or_create(
            slug="genai-workshop",
            defaults={"name": "Practical Generative AI Workshop", "starts_on": timezone.localdate()},
        )
        if reset:
            workshop.quizzes.all().delete()
        elif workshop.quizzes.exists():
            self.stdout.write("Quizzes already exist. Use --reset to replace them.")
            return

        now = timezone.localtime()
        three_pm = now.replace(hour=15, minute=0, second=0, microsecond=0)
        plan = [
            (1, "LLM applications", DAY_1, now),
            (2, "RAG: answers from your documents", DAY_2, three_pm + timedelta(days=1)),
            (3, "Agentic AI and tool calling", DAY_3, three_pm + timedelta(days=2)),
        ]
        for day, title, items, opens_at in plan:
            quiz = Quiz.objects.create(
                workshop=workshop, title=title, day=day, opens_at=opens_at, open_minutes=OPEN_MINUTES,
                time_limit_minutes=TIME_LIMIT_MINUTES, is_published=True,
            )
            for order, (text, choices, explanation) in enumerate(items, start=1):
                question = Question.objects.create(
                    quiz=quiz, text=text, explanation=explanation, order=order
                )
                # Rotate so the correct answer isn't always first.
                shift = order % len(choices)
                rotated = [(c, i == 0) for i, c in enumerate(choices)]
                rotated = rotated[-shift:] + rotated[:-shift] if shift else rotated
                Choice.objects.bulk_create(
                    Choice(question=question, text=c, is_correct=ok) for c, ok in rotated
                )
            self.stdout.write(f"Day {day}: {title}, {len(items)} questions, opens {opens_at:%a %d %b %H:%M}")
