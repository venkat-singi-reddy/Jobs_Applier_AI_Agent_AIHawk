import base64
import sys
from pathlib import Path
import traceback
from typing import Any, Dict, List, Optional, Tuple

import click
import inquirer
import yaml
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.service import Service as ChromeService
from webdriver_manager.chrome import ChromeDriverManager
import re
from src.libs.resume_and_cover_builder import ResumeFacade, ResumeGenerator, StyleManager
from src.resume_schemas.job_application_profile import JobApplicationProfile
from src.resume_schemas.resume import Resume
from src.logging import logger
from src.utils.chrome_utils import init_browser
from src.linkedin.search_url import (
    SORT_CODES,
    URL_FORMATS,
    search_urls_from_preferences,
)
from src.utils.constants import (
    PLAIN_TEXT_RESUME_YAML,
    SECRETS_YAML,
    WORK_PREFERENCES_YAML,
)
# from ai_hawk.bot_facade import AIHawkBotFacade
# from ai_hawk.job_manager import AIHawkJobManager
# from ai_hawk.llm.llm_manager import GPTAnswerer


class ConfigError(Exception):
    """Custom exception for configuration-related errors."""
    pass


class ConfigValidator:
    """Validates configuration and secrets YAML files."""

    EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
    REQUIRED_CONFIG_KEYS = {
        "remote": bool,
        "experience_level": dict,
        "job_types": dict,
        "date": dict,
        "positions": list,
        "locations": list,
        "location_blacklist": list,
        "distance": int,
        "company_blacklist": list,
        "title_blacklist": list,
    }
    EXPERIENCE_LEVELS = [
        "internship",
        "entry",
        "associate",
        "mid_senior_level",
        "director",
        "executive",
    ]
    JOB_TYPES = [
        "full_time",
        "contract",
        "part_time",
        "temporary",
        "internship",
        "other",
        "volunteer",
    ]
    DATE_FILTERS = ["all_time", "month", "week", "24_hours"]
    OPTIONAL_DATE_FILTERS = ["past_hour"]
    OPTIONAL_WORKPLACE_KEYS = ["hybrid", "onsite"]
    LINKEDIN_SEARCH_BOOL_KEYS = [
        "natural_language_keywords",
        "easy_apply_only",
        "open_external_apply",
        "under_10_applicants",
        "in_your_network",
    ]
    APPROVED_DISTANCES = {0, 5, 10, 25, 50, 100}

    @staticmethod
    def validate_email(email: str) -> bool:
        """Validate the format of an email address."""
        return bool(ConfigValidator.EMAIL_REGEX.match(email))

    @staticmethod
    def load_yaml(yaml_path: Path) -> dict:
        """Load and parse a YAML file."""
        try:
            with open(yaml_path, "r") as stream:
                return yaml.safe_load(stream)
        except yaml.YAMLError as exc:
            raise ConfigError(f"Error reading YAML file {yaml_path}: {exc}")
        except FileNotFoundError:
            raise ConfigError(f"YAML file not found: {yaml_path}")

    @classmethod
    def validate_config(cls, config_yaml_path: Path) -> dict:
        """Validate the main configuration YAML file."""
        parameters = cls.load_yaml(config_yaml_path)
        # Check for required keys and their types
        for key, expected_type in cls.REQUIRED_CONFIG_KEYS.items():
            if key not in parameters:
                if key in ["company_blacklist", "title_blacklist", "location_blacklist"]:
                    parameters[key] = []
                else:
                    raise ConfigError(f"Missing required key '{key}' in {config_yaml_path}")
            elif not isinstance(parameters[key], expected_type):
                if key in ["company_blacklist", "title_blacklist", "location_blacklist"] and parameters[key] is None:
                    parameters[key] = []
                else:
                    raise ConfigError(
                        f"Invalid type for key '{key}' in {config_yaml_path}. Expected {expected_type.__name__}."
                    )
        cls._validate_experience_levels(parameters["experience_level"], config_yaml_path)
        cls._validate_job_types(parameters["job_types"], config_yaml_path)
        cls._validate_date_filters(parameters["date"], config_yaml_path)
        cls._validate_list_of_strings(parameters, ["positions", "locations"], config_yaml_path)
        cls._validate_distance(parameters["distance"], config_yaml_path)
        cls._validate_blacklists(parameters, config_yaml_path)
        cls._validate_workplace(parameters, config_yaml_path)
        cls._validate_linkedin_search(parameters, config_yaml_path)
        return parameters

    @classmethod
    def _validate_workplace(cls, parameters: dict, config_path: Path):
        """``hybrid`` and ``onsite`` are optional booleans next to ``remote``."""
        for key in cls.OPTIONAL_WORKPLACE_KEYS:
            if key in parameters and not isinstance(parameters[key], bool):
                raise ConfigError(f"'{key}' must be a boolean in {config_path}")

    @classmethod
    def _validate_linkedin_search(cls, parameters: dict, config_path: Path):
        """Validate the optional ``linkedin_search`` block."""
        settings = parameters.get("linkedin_search")
        if settings is None:
            parameters["linkedin_search"] = {}
            return
        if not isinstance(settings, dict):
            raise ConfigError(f"'linkedin_search' must be a mapping in {config_path}")
        url_format = settings.get("url_format")
        if url_format is not None and url_format not in URL_FORMATS:
            raise ConfigError(
                f"linkedin_search.url_format must be one of {URL_FORMATS} in {config_path}"
            )
        for key in cls.LINKEDIN_SEARCH_BOOL_KEYS:
            if key in settings and not isinstance(settings[key], bool):
                raise ConfigError(f"linkedin_search.{key} must be a boolean in {config_path}")
        sort_by = settings.get("sort_by")
        if sort_by is not None and sort_by not in SORT_CODES:
            raise ConfigError(
                f"linkedin_search.sort_by must be one of {list(SORT_CODES)} in {config_path}"
            )
        hours = settings.get("posted_within_hours")
        if hours is not None and (isinstance(hours, bool) or not isinstance(hours, (int, float)) or hours <= 0):
            raise ConfigError(f"linkedin_search.posted_within_hours must be a positive number in {config_path}")
        companies = settings.get("companies") or []
        if not isinstance(companies, list) or not all(str(c).strip().isdigit() for c in companies):
            raise ConfigError(
                f"linkedin_search.companies must be a list of numeric LinkedIn company IDs in {config_path}"
            )
        geo_ids = settings.get("geo_ids") or {}
        if not isinstance(geo_ids, dict) or not all(str(v).strip().isdigit() for v in geo_ids.values()):
            raise ConfigError(
                f"linkedin_search.geo_ids must map location names to numeric geoIds in {config_path}"
            )
        for key in ("max_pages", "max_jobs"):
            value = settings.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
                raise ConfigError(f"linkedin_search.{key} must be a positive integer in {config_path}")
        profile_dir = settings.get("chrome_profile_dir")
        if profile_dir is not None and not isinstance(profile_dir, str):
            raise ConfigError(f"linkedin_search.chrome_profile_dir must be a string in {config_path}")
        cls._validate_claude_settings(settings.get("claude"), config_path)

    @staticmethod
    def _validate_claude_settings(claude: Any, config_path: Path):
        """Validate the optional ``linkedin_search.claude`` block."""
        if claude is None:
            return
        if not isinstance(claude, dict):
            raise ConfigError(f"linkedin_search.claude must be a mapping in {config_path}")
        if "enabled" in claude and not isinstance(claude["enabled"], bool):
            raise ConfigError(f"linkedin_search.claude.enabled must be a boolean in {config_path}")
        model = claude.get("model")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise ConfigError(f"linkedin_search.claude.model must be a model name in {config_path}")
        effort = claude.get("effort")
        if effort is not None and effort not in ("low", "medium", "high", "xhigh", "max"):
            raise ConfigError(
                f"linkedin_search.claude.effort must be low, medium, high, xhigh or max in {config_path}")
        min_score = claude.get("min_score")
        if min_score is not None and (isinstance(min_score, bool) or not isinstance(min_score, int)
                                      or not 0 <= min_score <= 10):
            raise ConfigError(f"linkedin_search.claude.min_score must be an integer 0-10 in {config_path}")

    @classmethod
    def _validate_experience_levels(cls, experience_levels: dict, config_path: Path):
        """Ensure experience levels are booleans."""
        for level in cls.EXPERIENCE_LEVELS:
            if not isinstance(experience_levels.get(level), bool):
                raise ConfigError(
                    f"Experience level '{level}' must be a boolean in {config_path}"
                )

    @classmethod
    def _validate_job_types(cls, job_types: dict, config_path: Path):
        """Ensure job types are booleans."""
        for job_type in cls.JOB_TYPES:
            if not isinstance(job_types.get(job_type), bool):
                raise ConfigError(
                    f"Job type '{job_type}' must be a boolean in {config_path}"
                )

    @classmethod
    def _validate_date_filters(cls, date_filters: dict, config_path: Path):
        """Ensure date filters are booleans."""
        for date_filter in cls.DATE_FILTERS:
            if not isinstance(date_filters.get(date_filter), bool):
                raise ConfigError(
                    f"Date filter '{date_filter}' must be a boolean in {config_path}"
                )
        for date_filter in cls.OPTIONAL_DATE_FILTERS:
            if date_filter in date_filters and not isinstance(date_filters[date_filter], bool):
                raise ConfigError(
                    f"Date filter '{date_filter}' must be a boolean in {config_path}"
                )

    @classmethod
    def _validate_list_of_strings(cls, parameters: dict, keys: list, config_path: Path):
        """Ensure specified keys are lists of strings."""
        for key in keys:
            if not all(isinstance(item, str) for item in parameters[key]):
                raise ConfigError(
                    f"'{key}' must be a list of strings in {config_path}"
                )

    @classmethod
    def _validate_distance(cls, distance: int, config_path: Path):
        """Validate the distance value."""
        if distance not in cls.APPROVED_DISTANCES:
            raise ConfigError(
                f"Invalid distance value '{distance}' in {config_path}. Must be one of: {cls.APPROVED_DISTANCES}"
            )

    @classmethod
    def _validate_blacklists(cls, parameters: dict, config_path: Path):
        """Ensure blacklists are lists."""
        for blacklist in ["company_blacklist", "title_blacklist", "location_blacklist"]:
            if not isinstance(parameters.get(blacklist), list):
                raise ConfigError(
                    f"'{blacklist}' must be a list in {config_path}"
                )
            if parameters[blacklist] is None:
                parameters[blacklist] = []

    @staticmethod
    def validate_secrets(secrets_yaml_path: Path) -> str:
        """Validate the secrets YAML file and retrieve the LLM API key."""
        secrets = ConfigValidator.load_yaml(secrets_yaml_path)
        mandatory_secrets = ["llm_api_key"]

        for secret in mandatory_secrets:
            if secret not in secrets:
                raise ConfigError(f"Missing secret '{secret}' in {secrets_yaml_path}")

            if not secrets[secret]:
                raise ConfigError(f"Secret '{secret}' cannot be empty in {secrets_yaml_path}")

        return secrets["llm_api_key"]


class FileManager:
    """Handles file system operations and validations."""

    REQUIRED_FILES = [SECRETS_YAML, WORK_PREFERENCES_YAML, PLAIN_TEXT_RESUME_YAML]

    @staticmethod
    def validate_data_folder(app_data_folder: Path) -> Tuple[Path, Path, Path, Path]:
        """Validate the existence of the data folder and required files."""
        if not app_data_folder.is_dir():
            raise FileNotFoundError(f"Data folder not found: {app_data_folder}")

        missing_files = [file for file in FileManager.REQUIRED_FILES if not (app_data_folder / file).exists()]
        if missing_files:
            raise FileNotFoundError(f"Missing files in data folder: {', '.join(missing_files)}")

        output_folder = app_data_folder / "output"
        output_folder.mkdir(exist_ok=True)

        return (
            app_data_folder / SECRETS_YAML,
            app_data_folder / WORK_PREFERENCES_YAML,
            app_data_folder / PLAIN_TEXT_RESUME_YAML,
            output_folder,
        )

    @staticmethod
    def get_uploads(plain_text_resume_file: Path) -> Dict[str, Path]:
        """Convert resume file paths to a dictionary."""
        if not plain_text_resume_file.exists():
            raise FileNotFoundError(f"Plain text resume file not found: {plain_text_resume_file}")

        uploads = {"plainTextResume": plain_text_resume_file}

        return uploads


def create_cover_letter(parameters: dict, llm_api_key: str):
    """
    Logic to create a CV.
    """
    try:
        logger.info("Generating a CV based on provided parameters.")

        # Carica il resume in testo semplice
        with open(parameters["uploads"]["plainTextResume"], "r", encoding="utf-8") as file:
            plain_text_resume = file.read()

        style_manager = StyleManager()
        available_styles = style_manager.get_styles()

        if not available_styles:
            logger.warning("No styles available. Proceeding without style selection.")
        else:
            # Present style choices to the user
            choices = style_manager.format_choices(available_styles)
            questions = [
                inquirer.List(
                    "style",
                    message="Select a style for the resume:",
                    choices=choices,
                )
            ]
            style_answer = inquirer.prompt(questions)
            if style_answer and "style" in style_answer:
                selected_choice = style_answer["style"]
                for style_name, (file_name, author_link) in available_styles.items():
                    if selected_choice.startswith(style_name):
                        style_manager.set_selected_style(style_name)
                        logger.info(f"Selected style: {style_name}")
                        break
            else:
                logger.warning("No style selected. Proceeding with default style.")
        questions = [
    inquirer.Text('job_url', message="Please enter the URL of the job description:")
        ]
        answers = inquirer.prompt(questions)
        job_url = answers.get('job_url')
        resume_generator = ResumeGenerator()
        resume_object = Resume(plain_text_resume)
        driver = init_browser()
        resume_generator.set_resume_object(resume_object)
        resume_facade = ResumeFacade(            
            api_key=llm_api_key,
            style_manager=style_manager,
            resume_generator=resume_generator,
            resume_object=resume_object,
            output_path=Path("data_folder/output"),
        )
        resume_facade.set_driver(driver)
        resume_facade.link_to_job(job_url)
        result_base64, suggested_name = resume_facade.create_cover_letter()         

        # Decodifica Base64 in dati binari
        try:
            pdf_data = base64.b64decode(result_base64)
        except base64.binascii.Error as e:
            logger.error("Error decoding Base64: %s", e)
            raise

        # Definisci il percorso della cartella di output utilizzando `suggested_name`
        output_dir = Path(parameters["outputFileDirectory"]) / suggested_name

        # Crea la cartella se non esiste
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            logger.info(f"Cartella di output creata o già esistente: {output_dir}")
        except IOError as e:
            logger.error("Error creating output directory: %s", e)
            raise
        
        output_path = output_dir / "cover_letter_tailored.pdf"
        try:
            with open(output_path, "wb") as file:
                file.write(pdf_data)
            logger.info(f"CV salvato in: {output_path}")
        except IOError as e:
            logger.error("Error writing file: %s", e)
            raise
    except Exception as e:
        logger.exception(f"An error occurred while creating the CV: {e}")
        raise


def create_resume_pdf_job_tailored(parameters: dict, llm_api_key: str):
    """
    Logic to create a CV.
    """
    try:
        logger.info("Generating a CV based on provided parameters.")

        # Carica il resume in testo semplice
        with open(parameters["uploads"]["plainTextResume"], "r", encoding="utf-8") as file:
            plain_text_resume = file.read()

        style_manager = StyleManager()
        available_styles = style_manager.get_styles()

        if not available_styles:
            logger.warning("No styles available. Proceeding without style selection.")
        else:
            # Present style choices to the user
            choices = style_manager.format_choices(available_styles)
            questions = [
                inquirer.List(
                    "style",
                    message="Select a style for the resume:",
                    choices=choices,
                )
            ]
            style_answer = inquirer.prompt(questions)
            if style_answer and "style" in style_answer:
                selected_choice = style_answer["style"]
                for style_name, (file_name, author_link) in available_styles.items():
                    if selected_choice.startswith(style_name):
                        style_manager.set_selected_style(style_name)
                        logger.info(f"Selected style: {style_name}")
                        break
            else:
                logger.warning("No style selected. Proceeding with default style.")
        questions = [inquirer.Text('job_url', message="Please enter the URL of the job description:")]
        answers = inquirer.prompt(questions)
        job_url = answers.get('job_url')
        resume_generator = ResumeGenerator()
        resume_object = Resume(plain_text_resume)
        driver = init_browser()
        resume_generator.set_resume_object(resume_object)
        resume_facade = ResumeFacade(            
            api_key=llm_api_key,
            style_manager=style_manager,
            resume_generator=resume_generator,
            resume_object=resume_object,
            output_path=Path("data_folder/output"),
        )
        resume_facade.set_driver(driver)
        resume_facade.link_to_job(job_url)
        result_base64, suggested_name = resume_facade.create_resume_pdf_job_tailored()         

        # Decodifica Base64 in dati binari
        try:
            pdf_data = base64.b64decode(result_base64)
        except base64.binascii.Error as e:
            logger.error("Error decoding Base64: %s", e)
            raise

        # Definisci il percorso della cartella di output utilizzando `suggested_name`
        output_dir = Path(parameters["outputFileDirectory"]) / suggested_name

        # Crea la cartella se non esiste
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            logger.info(f"Cartella di output creata o già esistente: {output_dir}")
        except IOError as e:
            logger.error("Error creating output directory: %s", e)
            raise
        
        output_path = output_dir / "resume_tailored.pdf"
        try:
            with open(output_path, "wb") as file:
                file.write(pdf_data)
            logger.info(f"CV salvato in: {output_path}")
        except IOError as e:
            logger.error("Error writing file: %s", e)
            raise
    except Exception as e:
        logger.exception(f"An error occurred while creating the CV: {e}")
        raise


def create_resume_pdf(parameters: dict, llm_api_key: str):
    """
    Logic to create a CV.
    """
    try:
        logger.info("Generating a CV based on provided parameters.")

        # Load the plain text resume
        with open(parameters["uploads"]["plainTextResume"], "r", encoding="utf-8") as file:
            plain_text_resume = file.read()

        # Initialize StyleManager
        style_manager = StyleManager()
        available_styles = style_manager.get_styles()

        if not available_styles:
            logger.warning("No styles available. Proceeding without style selection.")
        else:
            # Present style choices to the user
            choices = style_manager.format_choices(available_styles)
            questions = [
                inquirer.List(
                    "style",
                    message="Select a style for the resume:",
                    choices=choices,
                )
            ]
            style_answer = inquirer.prompt(questions)
            if style_answer and "style" in style_answer:
                selected_choice = style_answer["style"]
                for style_name, (file_name, author_link) in available_styles.items():
                    if selected_choice.startswith(style_name):
                        style_manager.set_selected_style(style_name)
                        logger.info(f"Selected style: {style_name}")
                        break
            else:
                logger.warning("No style selected. Proceeding with default style.")

        # Initialize the Resume Generator
        resume_generator = ResumeGenerator()
        resume_object = Resume(plain_text_resume)
        driver = init_browser()
        resume_generator.set_resume_object(resume_object)

        # Create the ResumeFacade
        resume_facade = ResumeFacade(
            api_key=llm_api_key,
            style_manager=style_manager,
            resume_generator=resume_generator,
            resume_object=resume_object,
            output_path=Path("data_folder/output"),
        )
        resume_facade.set_driver(driver)
        result_base64 = resume_facade.create_resume_pdf()

        # Decode Base64 to binary data
        try:
            pdf_data = base64.b64decode(result_base64)
        except base64.binascii.Error as e:
            logger.error("Error decoding Base64: %s", e)
            raise

        # Define the output directory using `suggested_name`
        output_dir = Path(parameters["outputFileDirectory"])

        # Write the PDF file
        output_path = output_dir / "resume_base.pdf"
        try:
            with open(output_path, "wb") as file:
                file.write(pdf_data)
            logger.info(f"Resume saved at: {output_path}")
        except IOError as e:
            logger.error("Error writing file: %s", e)
            raise
    except Exception as e:
        logger.exception(f"An error occurred while creating the CV: {e}")
        raise


def show_linkedin_search_urls(parameters: dict):
    """Print the LinkedIn job search URLs built from work_preferences.yaml."""
    urls = search_urls_from_preferences(parameters)
    print("\nLinkedIn job search URLs:")
    for url in urls:
        print(f"  {url}")
    print()
    return urls


def crawl_linkedin_jobs(parameters: dict):
    """Open LinkedIn, run every configured search and save the jobs found.

    With ``linkedin_search.claude.enabled`` Claude scores each job against the
    resume and jobs below ``min_score`` are skipped, and Claude is asked when a
    page is ambiguous. Recruiters go to the MongoDB ``recruiter_details``
    collection (``source: linkedin``) when MONGODB_URI is set.
    """
    from config import JOB_APPLICATIONS_DIR
    from src.linkedin.claude_assistant import ClaudeAssistant, api_key_from_secrets, claude_settings
    from src.linkedin.job_crawler import LinkedInJobCrawler, save_jobs
    from src.storage.mongo import RecruiterStore, get_database, mongo_settings

    settings = parameters.get("linkedin_search") or {}
    output_dir = Path(parameters.get("outputFileDirectory") or "data_folder/output") / JOB_APPLICATIONS_DIR
    claude = claude_settings(parameters)
    assistant, resume_text = None, ""
    if claude["enabled"]:
        assistant = ClaudeAssistant(
            model=claude["model"],
            effort=claude["effort"],
            api_key=api_key_from_secrets(parameters.get("secretsFile")),
        )
        resume_file = (parameters.get("uploads") or {}).get("plainTextResume")
        if resume_file:
            resume_text = Path(resume_file).read_text(encoding="utf-8")
        logger.info(f"Claude job scoring on ({claude['model']}, min score {claude['min_score']}).")

    recruiter_store = None
    mongo = mongo_settings(parameters)
    try:
        db = get_database(mongo["uri"], mongo["database"])
        recruiter_store = RecruiterStore(db, mongo["recruiters_collection"])
        logger.info(f"Saving recruiters to MongoDB {db.name}.{mongo['recruiters_collection']}")
    except Exception as exc:  # MongoUnavailable, or the server is unreachable / rejects us
        logger.warning(f"Recruiters will not be saved: {exc}")
        print(f"Warning: recruiters will not be saved: {exc}")

    driver = init_browser(profile_dir=settings.get("chrome_profile_dir") or None)
    try:
        crawler = LinkedInJobCrawler(
            driver, parameters,
            assistant=assistant, resume_text=resume_text,
            min_score=claude["min_score"] if assistant else 0,
            recruiter_store=recruiter_store,
        )
        crawler.ensure_logged_in()
        jobs = crawler.crawl()
        path = save_jobs(jobs, output_dir, scores=crawler.scores)
        logger.info(f"Saved {len(jobs)} jobs to {path}")
        print(f"Saved {len(jobs)} jobs to {path}")
        external = sum(1 for j in jobs if j.external_apply_url)
        print(f"Jobs with an external apply link: {external}")
        print(f"Recruiters captured this run: {len(crawler.recruiters)}"
              + (f" (saved to {mongo['recruiters_collection']})" if recruiter_store else " (not saved)"))
        return jobs
    finally:
        driver.quit()


def _configure_issue_capture(config: dict):
    """Record every error, exception and crawling ambiguity in MongoDB
    ``app_prompts`` (falls back to logging only when MongoDB isn't set up)."""
    from src.storage import app_prompts
    from src.storage.mongo import get_database, mongo_settings

    settings = mongo_settings(config)
    collection = None
    try:
        db = get_database(settings["uri"], settings["database"])
        collection = db[settings["prompts_collection"]]
        collection.find_one({}, {"_id": 1})  # fail fast if the server is unreachable
    except Exception as exc:
        logger.warning(f"Issues will only be logged, not saved to app_prompts: {exc}")
        collection = None
    app_prompts.configure(collection, config)


def handle_inquiries(selected_actions: List[str], parameters: dict, llm_api_key: str):
    """
    Decide which function to call based on the selected user actions.

    :param selected_actions: List of actions selected by the user.
    :param parameters: Configuration parameters dictionary.
    :param llm_api_key: API key for the language model.
    """
    try:
        if selected_actions:
            if "Generate Resume" == selected_actions:
                logger.info("Crafting a standout professional resume...")
                create_resume_pdf(parameters, llm_api_key)
                
            if "Generate Resume Tailored for Job Description" == selected_actions:
                logger.info("Customizing your resume to enhance your job application...")
                create_resume_pdf_job_tailored(parameters, llm_api_key)
                
            if "Generate Tailored Cover Letter for Job Description" == selected_actions:
                logger.info("Designing a personalized cover letter to enhance your job application...")
                create_cover_letter(parameters, llm_api_key)

            if "Show LinkedIn Job Search URLs" == selected_actions:
                show_linkedin_search_urls(parameters)

            if "Crawl LinkedIn Jobs" == selected_actions:
                logger.info("Crawling LinkedIn job search results...")
                crawl_linkedin_jobs(parameters)

        else:
            logger.warning("No actions selected. Nothing to execute.")
    except Exception as e:
        logger.exception(f"An error occurred while handling inquiries: {e}")
        raise

def prompt_user_action() -> str:
    """
    Use inquirer to ask the user which action they want to perform.

    :return: Selected action.
    """
    try:
        questions = [
            inquirer.List(
                'action',
                message="Select the action you want to perform:",
                choices=[
                    "Generate Resume",
                    "Generate Resume Tailored for Job Description",
                    "Generate Tailored Cover Letter for Job Description",
                    "Show LinkedIn Job Search URLs",
                    "Crawl LinkedIn Jobs",
                ],
            ),
        ]
        answer = inquirer.prompt(questions)
        if answer is None:
            print("No answer provided. The user may have interrupted.")
            return ""
        return answer.get('action', "")
    except Exception as e:
        print(f"An error occurred: {e}")
        return ""


def main():
    """Main entry point for the AIHawk Job Application Bot."""
    try:
        # Define and validate the data folder
        data_folder = Path("data_folder")
        secrets_file, config_file, plain_text_resume_file, output_folder = FileManager.validate_data_folder(data_folder)

        # Validate configuration and secrets
        config = ConfigValidator.validate_config(config_file)
        llm_api_key = ConfigValidator.validate_secrets(secrets_file)

        # Prepare parameters
        config["uploads"] = FileManager.get_uploads(plain_text_resume_file)
        config["outputFileDirectory"] = output_folder
        config["secretsFile"] = secrets_file
        _configure_issue_capture(config)

        # Interactive prompt for user to select actions
        selected_actions = prompt_user_action()

        # Handle selected actions and execute them
        handle_inquiries(selected_actions, config, llm_api_key)

    except ConfigError as ce:
        logger.error(f"Configuration error: {ce}")
        logger.error(
            "Refer to the configuration guide for troubleshooting: "
            "https://github.com/feder-cr/Auto_Jobs_Applier_AIHawk?tab=readme-ov-file#configuration"
        )
    except FileNotFoundError as fnf:
        logger.error(f"File not found: {fnf}")
        logger.error("Ensure all required files are present in the data folder.")
    except RuntimeError as re:
        logger.error(f"Runtime error: {re}")
        logger.debug(traceback.format_exc())
    except Exception as e:
        logger.exception(f"An unexpected error occurred: {e}")


if __name__ == "__main__":
    main()
