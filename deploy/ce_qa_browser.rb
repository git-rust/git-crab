# frozen_string_literal: true

# Load the pinned browser configuration without running RSpec or its account hooks.
require File.expand_path('qa.rb')
QA::Runtime::Scenario.define(:gitlab_address, 'about:blank')
QA::Runtime::Browser.configure!

marker = File.join(ENV.fetch('TMPDIR'), 'reset-status')
browser = QA::Runtime::Env.browser
raise unless %i[chrome firefox].include?(browser) && browser.to_s == ENV.fetch('QA_BROWSER')

session = Capybara::Session.new(browser)
begin
  # Capybara skips reset for an untouched session. Visit a blank page first.
  session.visit('about:blank')
  raise unless session.current_url == 'about:blank'
  # Local Selenium classes return a fixed browser symbol. Check the session response too.
  webdriver = session.driver.browser
  raise unless webdriver.browser == browser && webdriver.capabilities.browser_name == browser.to_s
  if (expected = ENV['GITLAB_E2E_CHROME_VERSION'])
    chrome = webdriver.capabilities['chrome'] || {}
    driver = chrome['chromedriverVersion'].to_s.split.first
    unless browser == :chrome && webdriver.capabilities.browser_version == expected && driver == expected
      File.write(marker, 'wrong-version')
      exit 43
    end
  end

  begin
    session.reset!
  rescue Selenium::WebDriver::Error::InvalidArgumentError
    File.write(marker, 'invalid-argument')
    exit 42
  end
ensure
  session.driver.quit
end

File.write(marker, 'passed')
