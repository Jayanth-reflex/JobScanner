"""Part 1.1: which jobs the scanner keeps."""

import pytest

from jobscanner.scanner import is_listing, job_keys, location_matches, matched_titles, requirements, sponsorship, title_matches


@pytest.mark.parametrize(
    "title, wanted, fits",
    [
        ("Senior Security Analyst", "security analyst", True),
        ("Analyst, Information Security", "Security Analyst", True),  # any order
        ("Cybersecurity Engineer", "Cyber Security Engineer", True),
        ("Security Engineer", "Security Analyst", False),  # every word is needed
        ("Insecurity Analyst", "Security Analyst", False),  # whole words only
    ],
)
def test_title_matches(title, wanted, fits):
    assert title_matches(title, wanted) is fits


def test_matched_titles_names_every_role_that_fits():
    roles = ["Security Analyst", "SOC Analyst", "Cloud Engineer"]
    assert matched_titles("SOC Security Analyst", roles) == ["Security Analyst", "SOC Analyst"]


@pytest.mark.parametrize(
    "title, found",
    [
        ("Security Guard", []),
        ("Security Guards", []),
        ("Security Guard and Security Officer", ["Security"]),  # one "security" is left
        ("Security Analyst", ["Security"]),
    ],
)
def test_matched_titles_ignores_the_words_of_a_minus_line(title, found):
    assert matched_titles(title, ["Security", "-security guard"]) == found


@pytest.mark.parametrize(
    "place, fits",
    [
        ("Dallas, TX", True),
        ("TX - Dallas", True),
        ("Austin, Texas", True),
        ("United States", True),
        ("New York, NY, USA", True),
        ("", True),
        ("Remote", True),
        ("100% Remote", True),  # no place shown is kept
        ("Charlotte,", True),  # the state is missing
        ("Toronto, Canada", False),
        ("Hyderabad, India", False),
        ("Pune,", False),
        ("London, UK", False),
        ("Remote, Germany", False),
        ("Berlin, DE", False),  # DE is Germany here, not Delaware
        ("Toronto, ON, CA", False),
        ("Vancouver, CA", False),
        ("Hyderabad, TG, IN", False),
        ("Bengaluru, IN", False),
        ("Tel Aviv, IL", False),
        ("Tbilisi, Georgia", False),
        ("Casablanca, MA", False),
        ("Bogota, CO", False),
        ("Wilmington, DE", True),  # the same codes, in the US
        ("San Jose, CA", True),
        ("Ontario, CA", True),
        ("Fort Wayne, IN", True),
        ("Atlanta, Georgia", True),
        ("Berlin, CT", True),
        ("Vancouver, WA", True),
        ("Washington, DC", True),
        ("Austin, TX, CA", True),  # two states
        ("Los Angeles, CA, US", True),
        ("Toronto, ON, CA; Dallas, TX", True),  # one of the places is enough
        ("San Diego, CA or Toronto, CA", True),
        ("Regina, SK, CA", False),
    ],
)
def test_location_matches_for_us(place, fits):
    assert location_matches(place, "US") is fits


@pytest.mark.parametrize(
    "text, years",
    [
        ("5+ years of experience in security.", "5"),
        ("Minimum three years experience required.", "3"),
        ("3-5 years of experience.", "3"),  # the lower end
        ("4 years of experience with a degree, or 8 years without.", "4"),
        ("2 years of SIEM experience.\n6 years of security experience.", "6"),  # the highest one asked for
        ("7 years of experience preferred.", ""),
        ("We have 25 years of experience serving clients.", ""),
        ("Great team, good coffee.", ""),
        ("2 years in a SOC environment", "2"),
        ("3-5 years working with SIEM tools.", "3"),
        ("Two years as a security analyst", "2"),
        ("Certification within 2 years in the role.", ""),
        ("Named best employer 3 years in a row.", ""),
        ("Grow 2 years with us.", ""),
        ("At least 24 months of experience in a SOC.", "2"),
        ("6 months of experience.", ""),
        ("This is an 18 month contract.", ""),
        ("Certification within 12 months of hire.", ""),
    ],
)
def test_requirements_years(text, years):
    assert requirements(text)[0] == years


@pytest.mark.parametrize(
    "text, needs",
    [
        ("Must be a US citizen.", "US citizenship"),
        ("U.S. citizenship is required.", "US citizenship"),
        ("US citizens and green card holders may apply.", ""),
        ("We hire regardless of citizenship status.", ""),
        ("Active Secret clearance is a must.", "security clearance"),
        ("TS/SCI with polygraph.", "security clearance"),
        ("Security clearance is not required.", ""),
        ("Security clearance preferred.", ""),
        ("Must be able to obtain and maintain a DoD Secret.", "security clearance"),
        ("Candidates must be eligible to obtain and maintain DoD Secret.", "security clearance"),
        ("Active TS or Secret is required.", "security clearance"),
        ("Active Directory, TS and Secret Server.", ""),
        ("Maintain secret keys and certificates in Vault.", ""),
        ("Candidates must be US Persons (ITAR).", "US person status"),
        ("Must be a U.S. person as defined by ITAR.", "US person status"),
        ("You support US persons who travel.", ""),
        ("You must work with data of US persons.", ""),
        ("Must be a US citizen.\nMust hold a Top Secret clearance.", "US citizenship; security clearance"),
    ],
)
def test_requirements_citizenship_and_clearance(text, needs):
    assert requirements(text)[1] == needs


@pytest.mark.parametrize(
    "text, answer",
    [
        ("We will sponsor H-1B visas for this role.", "Yes"),
        ("Visa sponsorship is available.", "Yes"),
        ("We are unable to sponsor visas.", "No"),
        ("No visa sponsorship.", "No"),
        ("Visa sponsorship is available.\nWe cannot sponsor for this job.", "No"),  # one "no" counts more
        ("Will you require visa sponsorship?", "Not stated"),  # a question of the form
        ("Do you need our company to sponsor your visa?", "Not stated"),
        ("Security analyst in Dallas.", "Not stated"),
    ],
)
def test_sponsorship(text, answer):
    assert sponsorship(text) == answer


@pytest.mark.parametrize(
    "url, listing",
    [
        ("https://example.com/", True),
        ("https://example.com/careers", True),
        ("https://example.com/careers/", True),
        ("https://example.com/search-jobs", True),
        ("https://example.com/list?team=security", True),  # the scanned page itself
        ("https://example.com/careers?jobId=12345", False),
        ("https://example.com/jobs/security-analyst", False),
    ],
)
def test_is_listing(url, listing):
    assert is_listing(url, "https://example.com/list?team=security") is listing


def job(link, company="Example Inc", title="Security Analyst"):
    return {"direct link": link, "company": company, "job title": title}


@pytest.mark.parametrize(
    "first, second, same",
    [
        (job("https://a.com/jobs/12345"), job("https://A.com/jobs/12345/?utm_source=mail"), True),
        (job("https://a.com/jobs/12345"), job("https://a.com/new-address/12345-security-analyst"), True),  # the site changed the link
        (job("https://a.com/jobs/12345"), job("https://a.com/jobs/12345/?gh_src=x", title="Senior Security Analyst"), True),  # a new title
        (job("https://a.com/jobs/12345"), job("https://a.com/jobs/67890"), False),
        (job("https://a.com/jobs/12345"), job("https://b.com/jobs/12345", company="Other Inc"), False),
        (job("https://a.com/9876543/jobs/12345"), job("https://a.com/9876543/jobs/67890"), False),  # the longer number is the company
        (job("https://a.com:54321/jobs/one"), job("https://a.com:54321/jobs/two"), False),  # a port is not a job number
    ],
)
def test_job_keys_find_the_same_job_twice(first, second, same):
    assert bool(job_keys(first) & job_keys(second)) is same
