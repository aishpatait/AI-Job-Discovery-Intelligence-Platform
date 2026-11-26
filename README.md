AI Job Discovery Intelligence Platform
An AI-powered job discovery platform that aggregates jobs from multiple sources, discovers companies through ATS providers, identifies remote opportunities, and helps candidates find relevant roles faster.

Features
Multi-source job aggregation
ATS company discovery
Company career page tracking
Remote job filtering
Visa sponsorship detection
Duplicate job removal
Excel export of opportunities
AI-powered job relevance scoring
Data Sources
FreeHire
RemoteOK
Himalayas
Jobicy
LandingJobs
Arbeitnow
JSearch (optional)
ATS Providers Supported
Greenhouse
Lever
Ashby
Workable
Teamtailor
SmartRecruiters
Technology Stack
Python
Pandas
SQLite
Requests
BeautifulSoup
OpenAI API
Selenium
Project Structure
ATS-Project/
├── src/
├── data/
├── exports/
├── logs/
├── companies.xlsx
├── jobs.xlsx
└── README.md
Installation
git clone https://github.com/aishpatait/AI-Job-Discovery-Intelligence-Platform.git

cd AI-Job-Discovery-Intelligence-Platform

pip install -r requirements.txt
Configuration
Create a .env file:

OPENAI_API_KEY=your_key
JSEARCH_API_KEY=your_key
Running the Application
python main.py
Example Workflow
Collect jobs from supported sources
Discover new companies
Check company ATS systems
Find active openings
Filter by remote, visa, and role criteria
Export results to Excel
Future Improvements
LinkedIn hiring signal detection
Recruiter discovery
Contact enrichment
Automated outreach workflows
Additional ATS integrations
Author
Aishwarya Patil
