# frozen_string_literal: true

require 'minitest/autorun'
require 'stringio'

module RSpec
  class << self
    attr_accessor :current_scope
  end

  def self.configuration
    Struct.new(:seed, :dry_run?).new(20_261, false)
  end

  module Core
    module Formatters
      def self.register(_formatter, *events)
        raise 'Missing formatter callbacks' unless %i[start message dump_summary].all? { |event| events.include?(event) }
      end
    end

    module Notifications
      StartNotification = Struct.new(:count)
      MessageNotification = Struct.new(:message)
      SummaryNotification = Struct.new(:example_count, :failure_count, :errors_outside_of_examples_count)
    end

    class Reporter
      def initialize(formatter)
        @formatter = formatter
      end

      def notify_non_example_exception(error, context)
        message("#{context} #{error.message}")
      end

      def message(text)
        @formatter.message(Notifications::MessageNotification.new(text))
      end
    end
  end
end

require_relative 'events'

class TestGitCrabEvents < Minitest::Test
  def setup
    @output = StringIO.new
    @formatter = GitCrabEvents.new(@output)
    @reporter = RSpec::Core::Reporter.new(@formatter)
  end

  def start(count = 1)
    @formatter.start(RSpec::Core::Notifications::StartNotification.new(count))
    assert_equal ['suite', 20_261, count, false], JSON.parse(@output.string)
    @output.string = String.new
  end

  def notify(scope, exception = Errno::ECONNREFUSED.new('private detail'))
    RSpec.current_scope = scope
    raise exception
  rescue StandardError => error
    @reporter.notify_non_example_exception(error, 'private context')
  end

  def summary(total: 1, outside: 1)
    @formatter.dump_summary(RSpec::Core::Notifications::SummaryNotification.new(total, 0, outside))
    JSON.parse(@output.string)
  end

  def test_after_suite
    start
    notify(:after_suite_hook)
    assert_equal ['summary', 1, 0, 1, %w[after_suite network_error]], summary
  end

  def test_after_context
    start
    notify(:after_context_hook)
    assert_equal ['summary', 1, 0, 1, %w[after_context network_error]], summary
  end

  def test_ordinary_message_even_during_rescue
    start
    RSpec.current_scope = :after_suite_hook
    begin
      raise Errno::ECONNREFUSED
    rescue Errno::ECONNREFUSED
      @reporter.message('An error occurred in an `after(:suite)` hook.')
    end
    assert_equal ['summary', 1, 0, 1], summary
  end

  def test_unknown_error_keeps_the_confirmed_hook
    start
    notify(:after_suite_hook, RuntimeError.new('private detail'))
    assert_equal ['summary', 1, 0, 1, %w[after_suite exception]], summary
  end

  def test_unknown_hook
    start
    notify(:suite)
    assert_equal ['summary', 1, 0, 1], summary
  end

  def test_multiple_outside_errors
    start
    notify(:after_context_hook)
    notify(:after_suite_hook)
    assert_equal ['summary', 1, 0, 2], summary(outside: 2)
  end

  def test_inconsistent_outside_count
    start
    notify(:after_context_hook)
    notify(:after_suite_hook)
    assert_equal ['summary', 1, 0, 1], summary
  end

  def test_no_examples
    start
    notify(:after_suite_hook)
    assert_equal ['summary', 0, 0, 1], summary(total: 0)
  end

  def test_partial_run
    start(2)
    notify(:after_suite_hook)
    assert_equal ['summary', 1, 0, 1], summary
  end

  def test_missing_start
    notify(:after_context_hook)
    assert_equal ['summary', 1, 0, 1], summary
  end

  def test_unconfirmed_error
    start
    notify(:after_suite_hook)
    assert_equal ['summary', 1, 0, 0], summary(outside: 0)
  end
end
